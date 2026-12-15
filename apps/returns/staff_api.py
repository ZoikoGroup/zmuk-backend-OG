"""Staff API for returns, delivery evidence and stock (Returns CTO Addendum v1.1 §05:
"staff evaluation and refund recording"). Mounted at /api/v1/returns/staff/.

Off by default: while RETURNS_STAFF_API_ENABLED is off every endpoint here
answers 404 to everyone, superusers included (dark deploy, Addendum v1.1).

Auth: DRF Token, and the user must be active staff. Each action then needs
its own Django permission, checked in the service it calls
(apps/returns/services, apps/shipments/services, apps/inventory/services);
those services also enforce separation of duties (different assessor, Finance
maker ≠ checker ≠ assessor, record ≠ second reviewer, agent ≠ supervisor,
stock count ≠ verifier). The views here only parse input, look records up,
call the service and shape the reply — no business rules live here.

Errors: {"code", "message", ...} with 400 (bad input), 403 (not allowed),
404 (unknown reference), 409 (refused by a rule / stale), 503 (Stripe
unavailable — nothing was changed).
"""

from __future__ import annotations

from datetime import datetime

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework import status
from rest_framework.permissions import BasePermission, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.inventory import services as inventory
from apps.inventory.models import StockPosition
from apps.orders import payment_verification
from apps.orders.models import CheckoutPayment, OrderItem
from apps.products.models import ProductVariant
from apps.shipments import services as shipments
from apps.shipments.models import DeliveryEvidence, Shipment, ShipmentItem

from .models import ManualRefundEntry, RefundAllocation, ReturnCase, ReturnIntake, ReturnItem
from .services import cases, deadlines, intake, refund_register, refunds

BAD_INPUT_CODES = {"BAD_INPUT", "BAD_QUANTITY", "BAD_AMOUNT", "BAD_TIME", "BAD_TARGET", "NO_ITEMS",
                   "WORDS_REQUIRED", "BASIS_REQUIRED", "NOTE_REQUIRED", "REASON_REQUIRED", "SOURCE_REQUIRED",
                   "EVIDENCE_REQUIRED", "REASON_CODE", "GROUND_REQUIRED"}


class IsActiveStaff(BasePermission):
    def has_permission(self, request, view):
        user = request.user
        return bool(user and user.is_authenticated and user.is_active and user.is_staff)


class Invalid(Exception):
    def __init__(self, message: str, field: str = ""):
        super().__init__(message)
        self.message, self.field = message, field


def _refused(exc) -> Response:
    code = getattr(exc, "code", "REFUSED")
    body = {"code": code, "message": getattr(exc, "message", str(exc)), **(getattr(exc, "extra", None) or {})}
    if code == "NOT_AUTHORISED":
        return Response(body, status=status.HTTP_403_FORBIDDEN)
    if code in BAD_INPUT_CODES:
        return Response(body, status=status.HTTP_400_BAD_REQUEST)
    return Response(body, status=status.HTTP_409_CONFLICT)


def _not_found(what: str) -> Response:
    return Response({"code": "NOT_FOUND", "message": f"{what} not found."}, status=status.HTTP_404_NOT_FOUND)


class StaffApiOff(Exception):
    """RETURNS_STAFF_API_ENABLED is off: every staff endpoint answers 404 (dark deploy)."""


def staff_api_enabled() -> bool:
    return bool(getattr(settings, "RETURNS_STAFF_API_ENABLED", False))


class StaffView(APIView):
    permission_classes = [IsAuthenticated, IsActiveStaff]
    read_perm = ""  # Django permission needed for GET

    def initial(self, request, *args, **kwargs):
        # Before authentication, so the endpoints look absent to everyone, superusers included.
        if not staff_api_enabled():
            raise StaffApiOff()
        super().initial(request, *args, **kwargs)

    def check_read(self, request):
        if self.read_perm and not request.user.has_perm(self.read_perm):
            return Response({"code": "NOT_AUTHORISED", "message": "You can't view this."},
                            status=status.HTTP_403_FORBIDDEN)
        return None

    def handle_exception(self, exc):
        if isinstance(exc, StaffApiOff):
            return Response({"code": "NOT_FOUND", "message": "Not found."}, status=status.HTTP_404_NOT_FOUND)
        if isinstance(exc, (cases.CaseRefused, shipments.EvidenceRefused, inventory.InventoryRefused)):
            return _refused(exc)
        if isinstance(exc, Invalid):
            return Response({"code": "BAD_INPUT", "message": exc.message, "field": exc.field},
                            status=status.HTTP_400_BAD_REQUEST)
        if isinstance(exc, payment_verification.StripeUnavailable):
            return Response({"code": "STRIPE_UNAVAILABLE",
                             "message": "Stripe could not be reached. Nothing was changed; try again."},
                            status=status.HTTP_503_SERVICE_UNAVAILABLE)
        return super().handle_exception(exc)


# ── input helpers ────────────────────────────────────────────────────────


def _str(data, name, required=False, max_len=None) -> str:
    value = data.get(name, "")
    value = "" if value is None else str(value).strip()
    if required and not value:
        raise Invalid(f"'{name}' is required.", name)
    return value[:max_len] if max_len else value


def _int(data, name, required=True, minimum=None) -> int | None:
    value = data.get(name)
    if value in (None, ""):
        if required:
            raise Invalid(f"'{name}' is required.", name)
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise Invalid(f"'{name}' must be a whole number.", name)
    if minimum is not None and number < minimum:
        raise Invalid(f"'{name}' must be at least {minimum}.", name)
    return number


def _bool(data, name) -> bool:
    value = data.get(name, False)
    return value is True or str(value).lower() in ("true", "1", "yes")


def _when(data, name, required=True) -> datetime | None:
    raw = data.get(name)
    if raw in (None, ""):
        if required:
            raise Invalid(f"'{name}' is required (ISO date-time).", name)
        return None
    value = parse_datetime(str(raw))
    if value is None:
        raise Invalid(f"'{name}' must be an ISO date-time.", name)
    if timezone.is_naive(value):
        value = timezone.make_aware(value, deadlines.UK)
    return value


def _version(data):
    return _int(data, "expected_version", required=False, minimum=1)


def _list(data, name) -> list:
    value = data.get(name)
    if not isinstance(value, list) or not value:
        raise Invalid(f"'{name}' must be a non-empty list.", name)
    return value


def _case(reference) -> ReturnCase | None:
    return ReturnCase.objects.select_related("payment").filter(reference=reference).first()


def _order(order_ref) -> CheckoutPayment | None:
    return CheckoutPayment.objects.filter(order_ref=order_ref).first()


def _require_perm(request, *perms):
    if not any(request.user.has_perm(p) for p in perms):
        raise cases.CaseRefused("NOT_AUTHORISED", "You don't have permission for this action.")


# ── output shapes ────────────────────────────────────────────────────────


def _iso(value):
    return value.isoformat() if value else None


def _user(user):
    return user.get_username() if user else None


def order_item_data(oi: OrderItem) -> dict:
    return {
        "id": oi.pk, "line_no": oi.line_no, "kind": oi.kind, "name": oi.name, "sku": oi.sku,
        "quantity": oi.quantity, "unit_gross_pence": oi.unit_gross_pence, "discount_pence": oi.discount_pence,
        "paid_pence": oi.paid_pence, "paid_vat_pence": oi.paid_vat_pence, "delivery_pence": oi.delivery_pence,
        "currency": oi.currency, "review_status": oi.review_status, "review_note": oi.review_note,
        "claimed_by_returns": cases.claimed_quantity(oi.pk),
        "refundable_pence": refunds.item_refundable(oi),
    }


def evidence_data(ev: DeliveryEvidence) -> dict:
    return {
        "id": ev.pk, "kind": ev.kind, "source": ev.source, "confidence": ev.confidence,
        "occurred_at": _iso(ev.occurred_at), "consignment": ev.consignment, "carrier": ev.carrier,
        "evidence_uri": ev.evidence_uri, "evidence_hash": ev.evidence_hash, "safe_place": ev.safe_place,
        "note": ev.note, "supersedes": ev.supersedes_id, "checked_by": _user(ev.checked_by),
        "checked_at": _iso(ev.checked_at), "recorded_at": _iso(ev.recorded_at), "effective": ev.effective,
        "second_review": ev.second_review, "second_review_reason": ev.second_review_reason,
        "second_reviewed_by": _user(ev.second_reviewed_by), "second_review_note": ev.second_review_note,
    }


def shipment_data(s: Shipment) -> dict:
    return {
        "id": s.pk, "carrier": s.carrier, "tracking_reference": s.tracking_reference, "service": s.service,
        "status": s.status, "dispatched_at": _iso(s.dispatched_at),
        "items": [{"order_item_id": i.order_item_id, "quantity": i.quantity, "serial_number": i.serial_number}
                  for i in s.items.all()],
        "evidence": [evidence_data(ev) for ev in s.evidence.all()],
    }


def allocation_data(a: RefundAllocation) -> dict:
    return {
        "id": a.pk, "kind": a.kind, "return_item_id": a.return_item_id, "order_item_id": a.order_item_id,
        "amount_pence": a.amount_pence, "currency": a.currency, "status": a.status, "basis": a.basis,
        "maker": _user(a.maker), "made_at": _iso(a.made_at), "checker": _user(a.checker),
        "checked_at": _iso(a.checked_at), "stripe_refund_id": a.stripe_refund.refund_id if a.stripe_refund else None,
        "note": a.note,
    }


def manual_refund_data(e: ManualRefundEntry) -> dict:
    return {
        "reference": e.reference, "case": e.case.reference, "order_ref": e.payment.order_ref,
        "refund_id": e.refund_id, "amount_pence": e.amount_pence, "currency": e.currency,
        "refunded_at": _iso(e.stripe_created_at), "stripe_status": e.stripe_status,
        "stripe_failure_reason": e.stripe_failure_reason, "stripe_checked_at": _iso(e.stripe_checked_at),
        "basis": e.basis, "completes_case": e.completes_case, "due_on": _iso(e.due_on), "due_rule": e.due_rule,
        "paid_late": e.paid_late, "status": e.status, "entered_by": _user(e.entered_by),
        "entered_at": _iso(e.entered_at), "checked_by": _user(e.checked_by), "checked_at": _iso(e.checked_at),
        "check_note": e.check_note, "voided_by": _user(e.voided_by), "voided_at": _iso(e.voided_at),
        "void_reason": e.void_reason,
    }


def case_summary(c: ReturnCase) -> dict:
    return {
        "reference": c.reference, "order_ref": c.payment.order_ref, "channel": c.channel, "reason": c.reason,
        "status": c.status, "entitlement": c.entitlement, "logistics_status": c.logistics_status,
        "financial_status": c.financial_status, "requested_remedy": c.requested_remedy,
        "next_deadline": _iso(c.next_deadline), "next_deadline_label": c.next_deadline_label,
        "deadline_needs_review": c.deadline_needs_review, "notice_received_at": _iso(c.notice_received_at),
        "version": c.version, "created_at": _iso(c.created_at),
    }


def case_detail(c: ReturnCase) -> dict:
    items = list(c.items.select_related("order_item"))
    return {
        **case_summary(c),
        "customer_description": c.customer_description, "withdrawn": c.withdrawn,
        "entitlement_ground": c.entitlement_ground, "entitlement_explanation": c.entitlement_explanation,
        "decided_by": _user(c.decided_by), "decided_at": _iso(c.decided_at), "review_count": c.review_count,
        "intake": c.intake.reference if c.intake else None, "closed_at": _iso(c.closed_at),
        "items": [{
            "id": ri.pk, "quantity": ri.quantity, "serial_number": ri.serial_number,
            "condition_note": ri.condition_note, "order_item": order_item_data(ri.order_item),
            "delivery": vars(shipments.delivery_position(ri.order_item)),
            "suggested_refund_pence": refunds.suggested_item_amount(ri),
        } for ri in items],
        "deadlines": [d.as_dict() for d in deadlines.for_case(c)],
        "refund_allocations": [allocation_data(a) for a in c.refund_allocations.select_related(
            "maker", "checker", "stripe_refund")],
        "stripe_refunds": [{"refund_id": r.refund_id, "amount_pence": r.amount_pence, "status": r.status,
                            "failure_reason": r.failure_reason} for r in c.stripe_refunds.all()],
        "manual_refunds": [manual_refund_data(e) for e in c.manual_refunds.select_related(
            "entered_by", "checked_by", "voided_by")],
        "manual_refund_remaining_pence": refund_register.case_remaining(c),
        "events": [{"at": _iso(e.created_at), "kind": e.kind, "from": e.from_status, "to": e.to_status,
                    "actor": _user(e.actor), "role": e.actor_role, "reason": e.reason, "detail": e.detail}
                   for e in c.events.select_related("actor")],
    }


def intake_data(i: ReturnIntake, full=False) -> dict:
    data = {
        "reference": i.reference, "received_at": _iso(i.received_at), "channel": i.channel,
        "notice_kind": i.notice_kind, "agent": _user(i.agent), "recorded_at": _iso(i.recorded_at),
        "verification": i.verification,
        "awaiting_supervisor": bool(i.proposal) and i.proposal.get("status") != "declined"
        and i.verification == ReturnIntake.Verification.UNVERIFIED,
    }
    if full:
        data.update({
            "customer_words": i.customer_words, "source_message_ref": i.source_message_ref,
            "claimed_order_ref": i.claimed_order_ref, "contact_email": i.contact_email,
            "contact_phone": i.contact_phone, "verification_reason_code": i.verification_reason_code,
            "verification_evidence": i.verification_evidence, "verified_by": _user(i.verified_by),
            "supervised_by": _user(i.supervised_by), "verified_at": _iso(i.verified_at),
            "order_ref": i.payment.order_ref if i.payment else None,
            "proposal": i.proposal, "proposed_by": _user(i.proposed_by), "proposed_at": _iso(i.proposed_at),
            "acknowledgment_text": intake.acknowledgment_text(i),
            "cases": [c.reference for c in i.cases.all()],
        })
    return data


def position_data(p: StockPosition) -> dict:
    return {
        "variant_id": p.variant_id, "sku": p.variant.sku, "name": str(p.variant), "on_hand": p.on_hand,
        "allocated": p.allocated, "available": p.available, "quarantined": p.quarantined, "damaged": p.damaged,
        "opening_recorded_by": _user(p.opening_recorded_by), "opening_recorded_at": _iso(p.opening_recorded_at),
        "opening_source_ref": p.opening_source_ref, "opening_verified_by": _user(p.opening_verified_by),
        "opening_verified_at": _iso(p.opening_verified_at),
    }


# ── return cases ─────────────────────────────────────────────────────────


class CaseListView(StaffView):
    """GET: the queue (soonest advisory deadline first). POST: open an assisted case from a verified notice."""

    read_perm = "returns.view_returncase"
    FILTERS = ("status", "entitlement", "logistics_status", "financial_status", "reason", "channel")

    def get(self, request):
        if (denied := self.check_read(request)) is not None:
            return denied
        qs = ReturnCase.objects.select_related("payment").order_by("next_deadline", "created_at")
        for name in self.FILTERS:
            if request.query_params.get(name):
                qs = qs.filter(**{name: request.query_params[name]})
        if request.query_params.get("needs_review") in ("1", "true"):
            qs = qs.filter(deadline_needs_review=True)
        if request.query_params.get("open") in ("1", "true"):
            qs = qs.exclude(status__in=ReturnCase.TERMINAL)
        if request.query_params.get("order_ref"):
            qs = qs.filter(payment__order_ref=request.query_params["order_ref"])
        limit = min(max(_int(request.query_params, "limit", required=False, minimum=1) or 50, 1), 200)
        offset = _int(request.query_params, "offset", required=False, minimum=0) or 0
        page = list(qs[offset: offset + limit])
        return Response({"count": qs.count(), "results": [case_summary(c) for c in page]})

    def post(self, request):
        _require_perm(request, intake.VERIFY_PERM)
        data = request.data
        payment = _order(_str(data, "order_ref", required=True))
        if payment is None:
            return _not_found("Order")
        notice = ReturnIntake.objects.filter(reference=_str(data, "intake_reference", required=True)).first()
        if notice is None:
            return _not_found("Notice")
        items = []
        for row in _list(data, "items"):
            if not isinstance(row, dict):
                raise Invalid("Each item must be an object.", "items")
            oi = OrderItem.objects.filter(pk=_int(row, "order_item_id"), payment=payment).first()
            if oi is None:
                raise Invalid("An item does not belong to this order.", "items")
            items.append((oi, _int(row, "quantity", minimum=1), _str(row, "serial_number", max_len=64)))
        case = cases.create_case(
            payment, items=items, reason=_str(data, "reason", required=True), channel=ReturnCase.Channel.ASSISTED,
            actor=request.user, customer=payment.user, intake=notice,
            idempotency_key=_str(data, "idempotency_key") or request.headers.get("Idempotency-Key", ""),
            description=_str(data, "description"),
            requested_remedy=_str(data, "requested_remedy") or ReturnCase.Remedy.UNDECIDED,
        )
        return Response(case_detail(case), status=status.HTTP_201_CREATED)


class CaseDetailView(StaffView):
    read_perm = "returns.view_returncase"

    def get(self, request, reference):
        if (denied := self.check_read(request)) is not None:
            return denied
        case = _case(reference)
        return _not_found("Return case") if case is None else Response(case_detail(case))


class _CaseAction(StaffView):
    def post(self, request, reference):
        case = _case(reference)
        if case is None:
            return _not_found("Return case")
        updated = self.act(request, case, request.data)
        updated = ReturnCase.objects.select_related("payment").get(pk=updated.pk)
        return Response(case_detail(updated))


class CaseTransitionView(_CaseAction):
    def act(self, request, case, data):
        _require_perm(request, cases.ASSESS_PERM)
        return cases.transition(case, _str(data, "to", required=True), actor=request.user, role="ops_assessor",
                                reason=_str(data, "reason"), expected_version=_version(data))


class CaseEntitlementView(_CaseAction):
    def act(self, request, case, data):
        return cases.decide_entitlement(case, actor=request.user, decision=_str(data, "decision", required=True),
                                        ground=_str(data, "ground"), explanation=_str(data, "explanation"),
                                        remedy=_str(data, "remedy"), expected_version=_version(data))


class CaseLogisticsView(_CaseAction):
    def act(self, request, case, data):
        return cases.set_logistics(case, _str(data, "to", required=True), actor=request.user,
                                   reason=_str(data, "reason"), evidence_ref=_str(data, "evidence_ref", max_len=200),
                                   expected_version=_version(data))


class CaseReviewView(_CaseAction):
    """Record a customer's request for internal review (goes to a different assessor)."""

    def act(self, request, case, data):
        _require_perm(request, cases.ASSESS_PERM, intake.VERIFY_PERM)
        return cases.request_review(case, actor=request.user, reason=_str(data, "reason", required=True))


class CaseWithdrawView(_CaseAction):
    """Record the customer's withdrawal (before any decision or receipt)."""

    def act(self, request, case, data):
        _require_perm(request, cases.ASSESS_PERM, intake.VERIFY_PERM)
        return cases.withdraw(case, actor=request.user, reason=_str(data, "reason", required=True))


# ── refunds ──────────────────────────────────────────────────────────────


class CaseAllocationsView(_CaseAction):
    """Finance maker proposes amounts. Body: {basis, lines: [{return_item_id?, order_item_id, amount_pence, kind}]}."""

    def act(self, request, case, data):
        lines = []
        for row in _list(data, "lines"):
            if not isinstance(row, dict):
                raise Invalid("Each line must be an object.", "lines")
            kind = _str(row, "kind") or RefundAllocation.Kind.ITEM
            oi = OrderItem.objects.filter(pk=_int(row, "order_item_id"), payment=case.payment).first()
            if oi is None:
                raise Invalid("An item does not belong to this order.", "lines")
            ri = None
            if row.get("return_item_id") not in (None, ""):
                ri = ReturnItem.objects.filter(pk=_int(row, "return_item_id"), case=case).first()
                if ri is None:
                    raise Invalid("That returned item is not on this case.", "lines")
            lines.append((ri, oi, _int(row, "amount_pence", minimum=1), kind))
        refunds.propose_allocation(case, actor=request.user, lines=lines, basis=_str(data, "basis", required=True))
        return case


class CaseStripeRefundView(_CaseAction):
    """Finance records a manual Stripe refund. Body: {refund_id, allocation_ids: [...]}."""

    def act(self, request, case, data):
        ids = [_int({"id": v}, "id") for v in _list(data, "allocation_ids")]
        allocations = list(RefundAllocation.objects.filter(pk__in=ids, case=case))
        if len(allocations) != len(set(ids)):
            raise Invalid("Every allocation must belong to this case.", "allocation_ids")
        refunds.record_stripe_refund(case, actor=request.user, refund_id=_str(data, "refund_id", required=True),
                                     allocations=allocations)
        return case


class _AllocationAction(StaffView):
    def post(self, request, pk):
        alloc = RefundAllocation.objects.select_related("case").filter(pk=pk).first()
        if alloc is None:
            return _not_found("Refund allocation")
        self.act(request, alloc, request.data)
        case = ReturnCase.objects.select_related("payment").get(pk=alloc.case_id)
        return Response(case_detail(case))


class AllocationApproveView(_AllocationAction):
    def act(self, request, alloc, data):
        refunds.approve_allocation(alloc, actor=request.user, note=_str(data, "note"))


class AllocationCancelView(_AllocationAction):
    def act(self, request, alloc, data):
        refunds.cancel_allocation(alloc, actor=request.user, note=_str(data, "note", required=True))


# ── temporary manual refund register (Addendum Q7) ──────────────────────


class CaseManualRefundView(_CaseAction):
    """Finance maker enters a refund made by hand in Stripe.
    Body: {refund_id, amount_pence, basis, completes_case (default true)}."""

    def act(self, request, case, data):
        refund_register.enter(
            case, actor=request.user, refund_id=_str(data, "refund_id", required=True),
            amount_pence=_int(data, "amount_pence", minimum=1), basis=_str(data, "basis", required=True),
            completes_case=True if data.get("completes_case") in (None, "") else _bool(data, "completes_case"),
        )
        return case


class ManualRefundListView(StaffView):
    """GET the register. Filters: status, order_ref, case, paid_late=1, stripe_status."""

    read_perm = "returns.view_manualrefundentry"

    def get(self, request):
        if (denied := self.check_read(request)) is not None:
            return denied
        qs = ManualRefundEntry.objects.select_related("case", "payment", "entered_by", "checked_by", "voided_by")
        params = request.query_params
        for name in ("status", "stripe_status"):
            if params.get(name):
                qs = qs.filter(**{name: params[name]})
        if params.get("order_ref"):
            qs = qs.filter(payment__order_ref=params["order_ref"])
        if params.get("case"):
            qs = qs.filter(case__reference=params["case"])
        if params.get("paid_late") in ("1", "true"):
            qs = qs.filter(paid_late=True)
        limit = min(max(_int(params, "limit", required=False, minimum=1) or 50, 1), 200)
        offset = _int(params, "offset", required=False, minimum=0) or 0
        return Response({"register_open": refund_register.is_open(), "count": qs.count(),
                         "results": [manual_refund_data(e) for e in qs[offset: offset + limit]]})


def _manual_entry(reference):
    return ManualRefundEntry.objects.select_related("case", "payment", "entered_by", "checked_by",
                                                    "voided_by").filter(reference=reference).first()


class ManualRefundDetailView(StaffView):
    read_perm = "returns.view_manualrefundentry"

    def get(self, request, reference):
        if (denied := self.check_read(request)) is not None:
            return denied
        entry = _manual_entry(reference)
        return _not_found("Register entry") if entry is None else Response(manual_refund_data(entry))


class ManualRefundActionView(StaffView):
    """POST …/check/ {note?} | query/ {note} | resubmit/ {note} | void/ {reason} | refresh/."""

    action = None

    def post(self, request, reference):
        entry = _manual_entry(reference)
        if entry is None or self.action is None:
            return _not_found("Register entry")
        data, user = request.data, request.user
        if self.action == "check":
            refund_register.check(entry, actor=user, note=_str(data, "note"))
        elif self.action == "query":
            refund_register.query(entry, actor=user, note=_str(data, "note"))
        elif self.action == "resubmit":
            refund_register.resubmit(entry, actor=user, note=_str(data, "note"))
        elif self.action == "void":
            refund_register.void(entry, actor=user, reason=_str(data, "reason"))
        else:
            refund_register.refresh(entry, actor=user)
        return Response(manual_refund_data(_manual_entry(reference)))


# ── intake (email / phone / post notices) ───────────────────────────────


class IntakeListView(StaffView):
    read_perm = "returns.view_returnintake"

    def get(self, request):
        if (denied := self.check_read(request)) is not None:
            return denied
        qs = ReturnIntake.objects.select_related("agent").order_by("-received_at")
        if request.query_params.get("verification"):
            qs = qs.filter(verification=request.query_params["verification"])
        if request.query_params.get("awaiting_supervisor") in ("1", "true"):
            qs = qs.filter(verification=ReturnIntake.Verification.UNVERIFIED, proposed_by__isnull=False)
        limit = min(_int(request.query_params, "limit", required=False, minimum=1) or 50, 200)
        return Response({"count": qs.count(), "results": [intake_data(i) for i in qs[:limit]]})

    def post(self, request):
        data = request.data
        notice = intake.record_intake(
            actor=request.user, received_at=_when(data, "received_at"), channel=_str(data, "channel", required=True),
            notice_kind=_str(data, "notice_kind", required=True),
            customer_words=_str(data, "customer_words", required=True),
            source_message_ref=_str(data, "source_message_ref", max_len=200),
            claimed_order_ref=_str(data, "claimed_order_ref", max_len=40),
            contact_email=_str(data, "contact_email"), contact_phone=_str(data, "contact_phone", max_len=40),
        )
        return Response(intake_data(notice, full=True), status=status.HTTP_201_CREATED)


def _intake(reference) -> ReturnIntake | None:
    return ReturnIntake.objects.filter(reference=reference).first()


class IntakeDetailView(StaffView):
    read_perm = "returns.view_returnintake"

    def get(self, request, reference):
        if (denied := self.check_read(request)) is not None:
            return denied
        notice = _intake(reference)
        return _not_found("Notice") if notice is None else Response(intake_data(notice, full=True))


class _IntakeAction(StaffView):
    def post(self, request, reference):
        notice = _intake(reference)
        if notice is None:
            return _not_found("Notice")
        return Response(intake_data(self.act(request, notice, request.data), full=True))


class IntakeProposeView(_IntakeAction):
    """Agent: propose assisted verification (step 1)."""

    def act(self, request, notice, data):
        payment = _order(_str(data, "order_ref", required=True))
        if payment is None:
            raise cases.CaseRefused("ORDER_NOT_FOUND", "Order not found.")
        facts = data.get("evidence_facts") or []
        if not isinstance(facts, list):
            raise Invalid("'evidence_facts' must be a list.", "evidence_facts")
        return intake.propose_assisted(notice, actor=request.user, payment=payment,
                                       evidence=_str(data, "evidence", required=True), evidence_facts=facts,
                                       reason_code=_str(data, "reason_code", required=True))


class IntakeDecideView(_IntakeAction):
    """Supervisor: approve or decline assisted verification (step 2, a different person)."""

    def act(self, request, notice, data):
        return intake.decide_assisted(notice, supervisor=request.user, approve=_bool(data, "approve"),
                                      note=_str(data, "note"))


class IntakeUnverifiableView(_IntakeAction):
    def act(self, request, notice, data):
        return intake.mark_unverifiable(notice, actor=request.user, evidence=_str(data, "evidence", required=True))


# ── orders, shipments and delivery evidence ─────────────────────────────


class OrderView(StaffView):
    """Everything staff need to assess an order: items, shipments, evidence, cases."""

    read_perm = "orders.view_orderitem"

    def get(self, request, order_ref):
        if (denied := self.check_read(request)) is not None:
            return denied
        payment = _order(order_ref)
        if payment is None:
            return _not_found("Order")
        items = list(OrderItem.objects.filter(payment=payment).order_by("line_no"))
        ships = Shipment.objects.filter(payment=payment).prefetch_related("items", "evidence").order_by("created_at")
        return Response({
            "order_ref": payment.order_ref, "status": payment.status, "amount_pence": payment.amount_pence,
            "currency": payment.currency, "email": payment.email, "paid_at": _iso(payment.payment_verified_at),
            "items": [{**order_item_data(oi),
                       "delivery": vars(shipments.delivery_position(oi)) if oi.kind == OrderItem.Kind.PRODUCT
                       else None} for oi in items],
            "shipments": [shipment_data(s) for s in ships],
            "return_cases": [case_summary(c) for c in ReturnCase.objects.filter(payment=payment)
                             .select_related("payment")],
        })


class OrderShipmentsView(StaffView):
    """Body: {carrier, tracking_reference, service, items: [{order_item_id, quantity, serial_number}]}."""

    def post(self, request, order_ref):
        payment = _order(order_ref)
        if payment is None:
            return _not_found("Order")
        data, items = request.data, []
        for row in _list(data, "items"):
            if not isinstance(row, dict):
                raise Invalid("Each item must be an object.", "items")
            oi = OrderItem.objects.filter(pk=_int(row, "order_item_id"), payment=payment).first()
            if oi is None:
                raise Invalid("An item does not belong to this order.", "items")
            items.append((oi, _int(row, "quantity", minimum=1), _str(row, "serial_number", max_len=64)))
        shipment = shipments.create_shipment(
            payment, actor=request.user, items=items, carrier=_str(data, "carrier", max_len=60),
            tracking_reference=_str(data, "tracking_reference", max_len=120), service=_str(data, "service", max_len=80))
        return Response(shipment_data(shipment), status=status.HTTP_201_CREATED)


class ShipmentEvidenceView(StaffView):
    def post(self, request, pk):
        shipment = Shipment.objects.filter(pk=pk).first()
        if shipment is None:
            return _not_found("Shipment")
        data = request.data
        supersedes = None
        if data.get("supersedes_id") not in (None, ""):
            supersedes = DeliveryEvidence.objects.filter(pk=_int(data, "supersedes_id"), shipment=shipment).first()
            if supersedes is None:
                raise Invalid("The evidence to supersede is not on this shipment.", "supersedes_id")
        shipments.record_evidence(
            shipment, kind=_str(data, "kind", required=True), source=_str(data, "source", required=True),
            occurred_at=_when(data, "occurred_at"), actor=request.user,
            consignment=_str(data, "consignment", max_len=120), carrier=_str(data, "carrier", max_len=60),
            evidence_uri=_str(data, "evidence_uri", max_len=500), evidence_hash=_str(data, "evidence_hash", max_len=128),
            safe_place=_bool(data, "safe_place"), note=_str(data, "note"), checked_at=_when(data, "checked_at", False),
            supersedes=supersedes, adverse_to_customer=_bool(data, "adverse_to_customer"),
        )
        shipment = Shipment.objects.prefetch_related("items", "evidence").get(pk=shipment.pk)
        return Response(shipment_data(shipment), status=status.HTTP_201_CREATED)


class EvidencePendingView(StaffView):
    read_perm = "shipments.view_deliveryevidence"

    def get(self, request):
        if (denied := self.check_read(request)) is not None:
            return denied
        qs = (DeliveryEvidence.objects.filter(second_review=DeliveryEvidence.SecondReview.PENDING)
              .select_related("shipment__payment", "checked_by").order_by("recorded_at"))
        return Response({"count": qs.count(), "results": [
            {**evidence_data(ev), "shipment_id": ev.shipment_id, "order_ref": ev.shipment.payment.order_ref}
            for ev in qs[:200]]})


class EvidenceSecondReviewView(StaffView):
    def post(self, request, pk):
        ev = DeliveryEvidence.objects.filter(pk=pk).first()
        if ev is None:
            return _not_found("Evidence")
        ev = shipments.second_review(ev, actor=request.user, approve=_bool(request.data, "approve"),
                                     note=_str(request.data, "note", required=True))
        return Response(evidence_data(ev))


# ── order item review (Finance) ──────────────────────────────────────────


class OrderItemReviewView(StaffView):
    """Finance confirms or annotates a flagged snapshot. Amounts can never be edited."""

    def post(self, request, pk):
        _require_perm(request, "orders.review_order_item")
        oi = OrderItem.objects.filter(pk=pk).first()
        if oi is None:
            return _not_found("Order item")
        review = _str(request.data, "review_status", required=True)
        if review not in OrderItem.Review.values:
            raise Invalid("Unknown review status.", "review_status")
        note = _str(request.data, "note", required=True)
        with transaction.atomic():
            oi = OrderItem.objects.select_for_update().get(pk=pk)
            oi.review_status = review
            oi.review_note = f"{oi.review_note}\n[{timezone.now():%Y-%m-%d %H:%M} {request.user.get_username()}] {note}".strip()
            oi.reviewed_by, oi.reviewed_at = request.user, timezone.now()
            oi.save(update_fields=["review_status", "review_note", "reviewed_by", "reviewed_at"])
        return Response(order_item_data(oi))


# ── stock ────────────────────────────────────────────────────────────────


class StockListView(StaffView):
    read_perm = "inventory.view_stockposition"

    def get(self, request):
        if (denied := self.check_read(request)) is not None:
            return denied
        qs = StockPosition.objects.select_related("variant__product", "opening_recorded_by", "opening_verified_by")
        if request.query_params.get("unverified") in ("1", "true"):
            qs = qs.filter(opening_verified_at__isnull=True)
        return Response({"count": qs.count(), "results": [position_data(p) for p in qs.order_by("variant_id")[:500]]})


class _StockAction(StaffView):
    def post(self, request, variant_id):
        variant = ProductVariant.objects.filter(pk=variant_id).first()
        if variant is None:
            return _not_found("Product variant")
        self.act(request, variant, request.data)
        position = StockPosition.objects.select_related("variant__product").get(variant=variant)
        return Response(position_data(position))


class StockOpeningView(_StockAction):
    def act(self, request, variant, data):
        inventory.record_opening(variant, _int(data, "quantity", minimum=0), actor=request.user,
                                 source_ref=_str(data, "source_ref", required=True, max_len=200))


class StockVerifyOpeningView(_StockAction):
    def act(self, request, variant, data):
        inventory.verify_opening(variant, actor=request.user)


class StockQuarantineView(_StockAction):
    """Inspection outcome for quarantined units. Needs an Idempotency-Key header (or `key`)."""

    def act(self, request, variant, data):
        key = _str(data, "key") or request.headers.get("Idempotency-Key", "").strip()
        if not key:
            raise Invalid("Send an Idempotency-Key header so a retry can't move stock twice.", "key")
        inventory.disposition_quarantine(variant, _int(data, "quantity", minimum=1),
                                         to=_str(data, "to", required=True), actor=request.user,
                                         reason=_str(data, "reason", required=True), key=f"{request.user.pk}:{key}"[:150])
