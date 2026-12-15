"""The only way a return case is created or changes (CTO v1.0 §04, Addendum v1.1 Q8–Q10).

Every write locks the case row (and the order items when quantities matter),
checks the move, bumps `version` and appends a ReturnEvent.

Main lifecycle (v1.0 §04):
    REQUESTED → REVIEW → RETURN_IN_TRANSIT → RECEIVED → ASSESSED
              → REFUND | REPAIR | REPLACEMENT → CLOSED
    CLOSED_NOT_UPHELD (ground + human explanation) ─ internal review ─▶ REVIEW
There is no REJECTED. Nothing is ever refused automatically: only a named
Operations assessor can decide "not upheld", and a review always goes to a
different assessor (Q9). Deadlines are advisory only (Q10).

Separate tracks: entitlement (decide_entitlement), logistics (set_logistics,
which also moves the main status forward and puts received devices into
quarantine), money (services/refunds.py).
"""

from __future__ import annotations

import logging

from django.db import transaction
from django.db.models import Sum
from django.utils import timezone

from apps.orders.models import CheckoutPayment, OrderItem

from ..models import ReturnCase, ReturnEvent, ReturnIntake, ReturnItem
from . import deadlines

logger = logging.getLogger("apps.returns")

S = ReturnCase.Status
L = ReturnCase.Logistics
EN = ReturnCase.Entitlement

ASSESS_PERM = "returns.assess_return"
LOGISTICS_PERM = "returns.manage_return_logistics"

ALLOWED = {
    S.REQUESTED: {S.REVIEW, S.RETURN_IN_TRANSIT, S.RECEIVED, S.CLOSED},
    S.REVIEW: {S.RETURN_IN_TRANSIT, S.RECEIVED, S.ASSESSED, S.CLOSED, S.CLOSED_NOT_UPHELD},
    S.RETURN_IN_TRANSIT: {S.RECEIVED, S.REVIEW},
    S.RECEIVED: {S.ASSESSED, S.REVIEW},
    S.ASSESSED: {S.REFUND, S.REPAIR, S.REPLACEMENT, S.CLOSED_NOT_UPHELD, S.REVIEW},
    S.REFUND: {S.CLOSED, S.REVIEW},
    S.REPAIR: {S.CLOSED, S.REVIEW},
    S.REPLACEMENT: {S.CLOSED, S.REVIEW},
    S.CLOSED_NOT_UPHELD: {S.REVIEW},
    S.CLOSED: set(),
}

LOGISTICS_ALLOWED = {
    L.NONE: {L.LABEL_SENT, L.IN_TRANSIT, L.RECEIVED},
    L.LABEL_SENT: {L.IN_TRANSIT, L.RECEIVED},
    L.IN_TRANSIT: {L.RECEIVED},
    L.RECEIVED: {L.QUARANTINED},
    L.QUARANTINED: {L.WITH_REPAIRER, L.DISPATCHED_BACK},
    L.WITH_REPAIRER: {L.DISPATCHED_BACK, L.QUARANTINED},
    L.DISPATCHED_BACK: {L.DELIVERED},
    L.DELIVERED: set(),
}

# Logistics events that move the main lifecycle forward when it is behind.
_MAIN_FOLLOWS = {
    L.LABEL_SENT: (S.RETURN_IN_TRANSIT, {S.REQUESTED, S.REVIEW}),
    L.IN_TRANSIT: (S.RETURN_IN_TRANSIT, {S.REQUESTED, S.REVIEW}),
    L.RECEIVED: (S.RECEIVED, {S.REQUESTED, S.REVIEW, S.RETURN_IN_TRANSIT}),
}


class CaseRefused(Exception):
    def __init__(self, code: str, message: str, **extra):
        super().__init__(message)
        self.code, self.message, self.extra = code, message, extra


def _staff(user, perm: str) -> bool:
    return bool(user is not None and user.is_authenticated and user.is_active and user.is_staff
                and user.has_perm(perm))


def _require(user, perm: str) -> None:
    if not _staff(user, perm):
        raise CaseRefused("NOT_AUTHORISED", "You don't have permission for this returns action.")


def _actor(user):
    return user if getattr(user, "is_authenticated", False) else None


def event(case, kind, *, actor=None, role="", reason="", from_status="", to_status="", **detail):
    return ReturnEvent.objects.create(case=case, kind=kind, actor=_actor(actor), actor_role=role[:30],
                                      reason=reason, from_status=from_status, to_status=to_status,
                                      detail=detail)


def _lock(case: ReturnCase, expected_version=None) -> ReturnCase:
    locked = ReturnCase.objects.select_for_update().get(pk=case.pk)
    if expected_version is not None and locked.version != expected_version:
        raise CaseRefused("STALE", "This case changed since you opened it. Reload and try again.")
    return locked


def _touch(case: ReturnCase, fields: list[str]) -> None:
    case.version += 1
    case.save(update_fields=list(set(fields) | {"version", "updated_at"}))


# ── creation ──────────────────────────────────────────────────────────────


def claimed_quantity(order_item_id: int) -> int:
    """Units of this order item already held by live return cases."""
    return (ReturnItem.objects.filter(order_item_id=order_item_id)
            .exclude(case__status=S.CLOSED_NOT_UPHELD).exclude(case__withdrawn=True)
            .aggregate(n=Sum("quantity"))["n"] or 0)


def create_case(payment: CheckoutPayment, *, items, reason: str, channel: str, actor=None, customer=None,
                intake: ReturnIntake | None = None, idempotency_key: str = "", description: str = "",
                requested_remedy: str = ReturnCase.Remedy.UNDECIDED) -> ReturnCase:
    """Open a case for `items` [(OrderItem, quantity[, serial])]. The reference is made here.

    Concurrent requests can never return more units than were bought: the
    order items are locked and existing live claims counted inside one
    transaction. The same idempotency key returns the same case.
    """
    if reason not in ReturnCase.Reason.values or channel not in ReturnCase.Channel.values:
        raise CaseRefused("BAD_INPUT", "Unknown reason or channel.")
    if requested_remedy not in ReturnCase.Remedy.values:
        raise CaseRefused("BAD_INPUT", "Unknown remedy.")
    if payment.status != CheckoutPayment.STATUS_PAID:
        raise CaseRefused("ORDER_NOT_PAID", "Returns can only be opened for paid orders.")
    if channel == ReturnCase.Channel.ASSISTED and intake is None:
        raise CaseRefused("INTAKE_REQUIRED", "An assisted case needs the original intake record.")
    if intake is not None and (intake.payment_id != payment.pk
                               or intake.verification not in (ReturnIntake.Verification.ORDER_EMAIL_LINK,
                                                              ReturnIntake.Verification.ASSISTED)):
        raise CaseRefused("INTAKE_NOT_VERIFIED", "Verify the person behind the notice before opening a case.")
    items = [tuple(i) + ("",) * (3 - len(i)) for i in items]
    if not items:
        raise CaseRefused("NO_ITEMS", "Choose at least one item to return.")
    key = (idempotency_key or "").strip()[:80]

    with transaction.atomic():
        CheckoutPayment.objects.select_for_update().get(pk=payment.pk)  # one case creation per order at a time
        if key:
            existing = ReturnCase.objects.filter(payment=payment, idempotency_key=key).first()
            if existing is not None:
                return existing

        ids = sorted({oi.pk for oi, _, _ in items})
        locked = {oi.pk: oi for oi in OrderItem.objects.select_for_update().filter(pk__in=ids).order_by("pk")}
        wanted: dict[int, int] = {}
        for oi, qty, _ in items:
            row = locked.get(oi.pk)
            if row is None or row.payment_id != payment.pk:
                raise CaseRefused("WRONG_ORDER", "An item does not belong to this order.")
            if row.kind != OrderItem.Kind.PRODUCT:
                # Acceptance test 86: SIM / plan lines are never handled by device returns.
                raise CaseRefused("NOT_A_DEVICE", "Only devices and accessories are returned here.")
            if int(qty) < 1:
                raise CaseRefused("BAD_QUANTITY", "Quantities must be at least 1.")
            wanted[row.pk] = wanted.get(row.pk, 0) + int(qty)
        for pk, qty in wanted.items():
            already = claimed_quantity(pk)
            if already + qty > locked[pk].quantity:
                raise CaseRefused("OVER_RETURN", "That is more than was bought (or already in another return).",
                                  order_item=pk, bought=locked[pk].quantity, already=already)

        notice_at = intake.received_at if intake is not None else timezone.now()
        case = ReturnCase.objects.create(
            payment=payment, customer=customer if getattr(customer, "is_authenticated", False) else None,
            channel=channel, intake=intake, reason=reason, customer_description=description,
            requested_remedy=requested_remedy, notice_received_at=notice_at, idempotency_key=key,
            created_by=_actor(actor),
        )
        for pk, qty in wanted.items():
            serial = next((s for oi, _, s in items if oi.pk == pk and s), "")
            ReturnItem.objects.create(case=case, order_item=locked[pk], quantity=qty,
                                      serial_number=str(serial)[:64])
        event(case, "created", actor=actor, role=channel, to_status=case.status,
              items={str(pk): q for pk, q in wanted.items()}, notice_received_at=notice_at.isoformat())
        _refresh_deadlines(case)
    return case


# ── main lifecycle ────────────────────────────────────────────────────────


def _guard(case: ReturnCase, to: str, actor) -> None:
    if to == S.ASSESSED and case.entitlement == EN.PENDING:
        raise CaseRefused("NO_DECISION", "Record the entitlement decision before marking the case assessed.")
    if to in (S.REFUND, S.REPAIR, S.REPLACEMENT) and case.entitlement not in (EN.UPHELD, EN.PARTIALLY_UPHELD):
        raise CaseRefused("NOT_UPHELD", "A remedy needs an upheld (or partly upheld) decision.")
    if to == S.CLOSED_NOT_UPHELD:
        if case.entitlement != EN.NOT_UPHELD or not case.entitlement_ground or not case.entitlement_explanation:
            raise CaseRefused("GROUND_REQUIRED",
                              "Closing as not upheld needs the recorded decision, ground and explanation.")
        if not _staff(actor, ASSESS_PERM):
            raise CaseRefused("NOT_AUTHORISED", "Only an Operations assessor can close a claim as not upheld.")
    if to == S.CLOSED:
        if case.status == S.REFUND and case.financial_status != ReturnCase.Financial.SUCCEEDED:
            raise CaseRefused("REFUND_NOT_CONFIRMED", "Close only once Stripe confirms the refund succeeded.")
        if case.status in (S.REPAIR, S.REPLACEMENT) and case.logistics_status != L.DELIVERED:
            raise CaseRefused("NOT_DELIVERED_BACK", "Close only once the repaired/replacement goods are delivered.")
        if case.status in (S.REQUESTED, S.REVIEW) and not case.withdrawn:
            raise CaseRefused("USE_WITHDRAW", "An undecided case closes only if the customer withdraws it.")
    if case.status == S.CLOSED_NOT_UPHELD and to == S.REVIEW:
        raise CaseRefused("USE_REVIEW", "Reopen a not-upheld case with request_review().")


def transition(case: ReturnCase, to: str, *, actor, role: str = "staff", reason: str = "",
               expected_version=None, _locked=False, **detail) -> ReturnCase:
    with transaction.atomic():
        locked = case if _locked else _lock(case, expected_version)
        if to not in ALLOWED.get(locked.status, set()):
            raise CaseRefused("BAD_TRANSITION",
                              f"A case can't go from {locked.get_status_display()} to {S(to).label}.")
        _guard(locked, to, actor)
        before = locked.status
        locked.status = to
        fields = ["status"]
        if to in ReturnCase.TERMINAL:
            locked.closed_at = timezone.now()
            fields.append("closed_at")
        _touch(locked, fields)
        event(locked, "status", actor=actor, role=role, reason=reason, from_status=before, to_status=to, **detail)
    return locked


def decide_entitlement(case: ReturnCase, *, actor, decision: str, ground: str = "", explanation: str = "",
                       remedy: str = "", expected_version=None) -> ReturnCase:
    """The Operations assessor's decision (separate from logistics and money)."""
    _require(actor, ASSESS_PERM)
    if decision not in (EN.UPHELD, EN.PARTIALLY_UPHELD, EN.NOT_UPHELD):
        raise CaseRefused("BAD_INPUT", "Decision must be upheld, partially upheld or not upheld.")
    if decision == EN.NOT_UPHELD and (not ground.strip() or not explanation.strip()):
        raise CaseRefused("GROUND_REQUIRED", "Not upheld needs a ground code and a human explanation.")
    with transaction.atomic():
        locked = _lock(case, expected_version)
        if locked.status in ReturnCase.TERMINAL:
            raise CaseRefused("CLOSED", "This case is closed.")
        if actor.pk in (locked.excluded_assessors or []):
            raise CaseRefused("SAME_ASSESSOR", "A review must be decided by a different assessor.")
        locked.entitlement, locked.entitlement_ground = decision, ground.strip()[:60]
        locked.entitlement_explanation = explanation.strip()
        locked.decided_by, locked.decided_at = actor, timezone.now()
        fields = ["entitlement", "entitlement_ground", "entitlement_explanation", "decided_by", "decided_at"]
        if remedy:
            if remedy not in ReturnCase.Remedy.values:
                raise CaseRefused("BAD_INPUT", "Unknown remedy.")
            locked.requested_remedy = remedy
            fields.append("requested_remedy")
        _touch(locked, fields)
        event(locked, "entitlement", actor=actor, role="ops_assessor", reason=explanation,
              decision=decision, ground=ground, remedy=remedy)
        _refresh_deadlines(locked)
    return locked


def request_review(case: ReturnCase, *, actor=None, reason: str = "") -> ReturnCase:
    """Internal review of a not-upheld claim (Q9). No time bar is enforced here:
    any review window is an operational target, never a bar to statutory rights."""
    with transaction.atomic():
        locked = _lock(case)
        if locked.status != S.CLOSED_NOT_UPHELD:
            raise CaseRefused("NOT_REVIEWABLE", "Only a not-upheld case can be sent for internal review.")
        excluded = list(locked.excluded_assessors or [])
        if locked.decided_by_id and locked.decided_by_id not in excluded:
            excluded.append(locked.decided_by_id)
        before = locked.status
        locked.excluded_assessors = excluded
        locked.status, locked.closed_at = S.REVIEW, None
        locked.entitlement, locked.review_count = EN.PENDING, locked.review_count + 1
        locked.review_requested_at = timezone.now()
        _touch(locked, ["excluded_assessors", "status", "closed_at", "entitlement", "review_count",
                        "review_requested_at"])
        event(locked, "review_requested", actor=actor, role="customer" if actor is None else "staff",
              reason=reason, from_status=before, to_status=S.REVIEW, previous_decision_by=locked.decided_by_id)
    return locked


def withdraw(case: ReturnCase, *, actor=None, reason: str = "") -> ReturnCase:
    """The customer withdraws before any decision or receipt."""
    with transaction.atomic():
        locked = _lock(case)
        if locked.status not in (S.REQUESTED, S.REVIEW) or locked.entitlement != EN.PENDING:
            raise CaseRefused("TOO_LATE", "This case can no longer be withdrawn; contact us instead.")
        locked.withdrawn = True
        _touch(locked, ["withdrawn"])
        return transition(locked, S.CLOSED, actor=actor, role="customer", reason=reason or "Withdrawn",
                          _locked=True)


# ── logistics track ───────────────────────────────────────────────────────


def set_logistics(case: ReturnCase, to: str, *, actor, reason: str = "", evidence_ref: str = "",
                  expected_version=None) -> ReturnCase:
    _require(actor, LOGISTICS_PERM)
    with transaction.atomic():
        locked = _lock(case, expected_version)
        if to not in LOGISTICS_ALLOWED.get(locked.logistics_status, set()):
            raise CaseRefused("BAD_TRANSITION",
                              f"Logistics can't go from {locked.get_logistics_status_display()} to {L(to).label}.")
        before = locked.logistics_status
        locked.logistics_status = to
        _touch(locked, ["logistics_status"])
        event(locked, "logistics", actor=actor, role="operations", reason=reason, from_status=before,
              to_status=to, evidence_ref=evidence_ref)
        if to == L.QUARANTINED:
            _quarantine_items(locked, actor)
        follow = _MAIN_FOLLOWS.get(to)
        if follow and locked.status in follow[1] and follow[0] in ALLOWED[locked.status]:
            transition(locked, follow[0], actor=actor, role="operations", reason=f"Logistics: {L(to).label}",
                       _locked=True)
        _refresh_deadlines(locked)
    return locked


def _quarantine_items(case: ReturnCase, actor) -> None:
    """Returned devices go into quarantine stock, never straight back to sellable (v1.0 §05)."""
    from apps.inventory import services as inventory

    for item in case.items.select_related("order_item__product_variant"):
        variant = item.order_item.product_variant
        if variant is None:
            event(case, "quarantine_skipped", actor=actor, reason="Order item has no product variant",
                  return_item=item.pk)
            continue
        inventory.receive_return(variant, item.quantity, reference=case.reference,
                                 key=f"{case.reference}:{item.pk}", actor=actor)


# ── deadlines ─────────────────────────────────────────────────────────────


def _refresh_deadlines(case: ReturnCase) -> None:
    try:
        due, label, needs = deadlines.next_alert(deadlines.for_case(case))
    except Exception:  # advisory only: never blocks a case change
        logger.exception("Deadline calculation failed for %s", case.reference)
        due, label, needs = None, "", True
    ReturnCase.objects.filter(pk=case.pk).update(next_deadline=due, next_deadline_label=label[:80],
                                                 deadline_needs_review=needs)
    case.next_deadline, case.next_deadline_label, case.deadline_needs_review = due, label[:80], needs
