"""Refund amounts and Stripe refund records (CTO v1.0 §05, Addendum v1.1 Q7, Q11, Q13).

Three different people for money movement (Q7):
    Operations assessor  — decides entitlement (services/cases.py)
    Finance maker        — `propose_allocation`: how much, for which item
    Finance checker      — `approve_allocation`: a different person again
Finance then issues the refund MANUALLY in Stripe (automated creation stays
OFF) and `record_stripe_refund` links it: the Refund is retrieved from Stripe
server-side and must belong to the order's own pinned PaymentIntent, be in
the order currency, equal the approved allocations, and keep the order's
cumulative refunds within what was charged.

Caps (Q11), all under row locks:
* per item:     live allocations ≤ the item's paid amount (OrderItem.paid_pence)
* delivery:     only when every device in the order is being returned
                (cancellation of the whole goods contract), ≤ its delivery share
* per order:    live allocations and recorded Stripe refunds ≤ amount charged

Status always comes from Stripe's Refund object, never from charge.refunded
alone (Q13). Pending, succeeded, failed, canceled and partial are kept apart.

Everything here needs RETURNS_REFUND_RECORDING_ENABLED (off by default).
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone as dt_timezone

from django.conf import settings
from django.db import transaction
from django.db.models import Sum
from django.utils import timezone

from apps.orders import payment_verification
from apps.orders.models import CheckoutPayment, OrderItem

from ..models import ManualRefundEntry, RefundAllocation, ReturnCase, ReturnItem, StripeRefund
from .cases import CaseRefused, _require, claimed_quantity, event

logger = logging.getLogger("apps.returns")

MAKER_PERM = "returns.make_refund_allocation"
CHECKER_PERM = "returns.check_refund_allocation"
RECORD_PERM = "returns.record_stripe_refund"

A = RefundAllocation.Status
F = ReturnCase.Financial
SR = StripeRefund.Status
LIVE_REFUND = (SR.PENDING, SR.REQUIRES_ACTION, SR.SUCCEEDED)


def enabled() -> bool:
    return bool(getattr(settings, "RETURNS_REFUND_RECORDING_ENABLED", False))


def _require_enabled() -> None:
    if not enabled():
        raise CaseRefused("REFUND_RECORDING_OFF",
                          "Refund recording is switched off. Use the authorised manual Finance process "
                          "and the temporary controlled register (Addendum Q7).")


def _id(value) -> str:
    return str(value.get("id") or "") if isinstance(value, dict) else str(value or "")


def _allocated(order_item_id: int, kind: str) -> int:
    return (RefundAllocation.objects.filter(order_item_id=order_item_id, kind=kind, status__in=RefundAllocation.LIVE)
            .aggregate(n=Sum("amount_pence"))["n"] or 0)


def _order_allocated(payment_id: int) -> int:
    return (RefundAllocation.objects.filter(case__payment_id=payment_id, status__in=RefundAllocation.LIVE)
            .aggregate(n=Sum("amount_pence"))["n"] or 0)


def item_refundable(order_item: OrderItem) -> int:
    """Pence of this item still available to refund (paid minus live allocations)."""
    return max(order_item.paid_pence - _allocated(order_item.pk, RefundAllocation.Kind.ITEM), 0)


def suggested_item_amount(return_item: ReturnItem) -> int:
    """Pro rata share of what was actually paid for the returned units (Q11).

    Deterministic: units are valued at floor(paid / qty), and the last unit of
    the line carries the remaining pennies.
    """
    oi = return_item.order_item
    if not oi.quantity:
        return 0
    per_unit, remainder = divmod(oi.paid_pence, oi.quantity)
    already_units = max(claimed_quantity(oi.pk) - return_item.quantity, 0)
    amount = per_unit * return_item.quantity
    if already_units + return_item.quantity >= oi.quantity:
        amount += remainder
    return min(amount, item_refundable(oi))


def _whole_order_returned(payment: CheckoutPayment) -> bool:
    devices = OrderItem.objects.filter(payment=payment, kind=OrderItem.Kind.PRODUCT)
    return devices.exists() and all(claimed_quantity(oi.pk) >= oi.quantity for oi in devices)


def propose_allocation(case: ReturnCase, *, actor, lines, basis: str = "") -> list[RefundAllocation]:
    """Finance maker. `lines`: [(ReturnItem|None, OrderItem, amount_pence, kind)]."""
    _require_enabled()
    _require(actor, MAKER_PERM)
    if not (basis or "").strip():
        raise CaseRefused("BASIS_REQUIRED", "Explain how the amounts were worked out.")
    with transaction.atomic():
        locked = ReturnCase.objects.select_for_update().get(pk=case.pk)
        CheckoutPayment.objects.select_for_update().get(pk=locked.payment_id)
        if locked.entitlement not in (ReturnCase.Entitlement.UPHELD, ReturnCase.Entitlement.PARTIALLY_UPHELD):
            raise CaseRefused("NOT_UPHELD", "Refunds need an upheld decision by the Operations assessor.")
        if locked.decided_by_id == actor.pk:
            raise CaseRefused("SAME_PERSON", "The Finance maker must not be the assessor.")
        ids = sorted({oi.pk for _, oi, _, _ in lines})
        items = {oi.pk: oi for oi in OrderItem.objects.select_for_update().filter(pk__in=ids).order_by("pk")}
        created, order_total = [], _order_allocated(locked.payment_id)
        for return_item, oi, amount, kind in lines:
            oi = items.get(oi.pk)
            amount = int(amount)
            if oi is None or oi.payment_id != locked.payment_id:
                raise CaseRefused("WRONG_ORDER", "An item does not belong to this order.")
            if amount <= 0:
                raise CaseRefused("BAD_AMOUNT", "Amounts must be positive.")
            if kind == RefundAllocation.Kind.ITEM:
                if return_item is None or return_item.case_id != locked.pk or return_item.order_item_id != oi.pk:
                    raise CaseRefused("WRONG_ITEM", "Item refunds must name this case's returned item.")
                cap = oi.paid_pence - _allocated(oi.pk, kind)
            elif kind == RefundAllocation.Kind.DELIVERY:
                if not _whole_order_returned(locked.payment):
                    raise CaseRefused("NOT_WHOLE_ORDER",
                                      "Delivery is refunded only when the whole goods order is cancelled/returned.")
                cap = oi.delivery_pence - _allocated(oi.pk, kind)
            else:
                raise CaseRefused("BAD_INPUT", "Unknown allocation kind.")
            if amount > cap:
                raise CaseRefused("OVER_CAP", f"That is more than remains refundable for this item ({max(cap, 0)}p).")
            order_total += amount
            if order_total > locked.payment.amount_pence:
                raise CaseRefused("OVER_ORDER_CAP", "Refunds would exceed what the order was charged.")
            created.append(RefundAllocation.objects.create(
                case=locked, kind=kind, return_item=return_item, order_item=oi, amount_pence=amount,
                currency=locked.payment.currency, basis=basis.strip(), maker=actor,
            ))
        event(locked, "refund_proposed", actor=actor, role="finance_maker", reason=basis,
              allocations=[a.pk for a in created], total=sum(a.amount_pence for a in created))
    return created


def approve_allocation(allocation: RefundAllocation, *, actor, note: str = "") -> RefundAllocation:
    """Finance checker: a different person from the maker and the assessor."""
    _require_enabled()
    _require(actor, CHECKER_PERM)
    with transaction.atomic():
        alloc = RefundAllocation.objects.select_for_update().select_related("case").get(pk=allocation.pk)
        if alloc.status != A.PROPOSED:
            raise CaseRefused("NOT_PROPOSED", "Only a proposed amount can be approved.")
        if actor.pk in (alloc.maker_id, alloc.case.decided_by_id):
            raise CaseRefused("SAME_PERSON", "The checker must differ from the maker and the assessor.")
        alloc.status, alloc.checker, alloc.checked_at, alloc.note = A.APPROVED, actor, timezone.now(), note
        alloc.save(update_fields=["status", "checker", "checked_at", "note"])
        event(alloc.case, "refund_approved", actor=actor, role="finance_checker", reason=note, allocation=alloc.pk)
        sync_financial_status(alloc.case)
    return alloc


def cancel_allocation(allocation: RefundAllocation, *, actor, note: str) -> RefundAllocation:
    _require(actor, MAKER_PERM)
    with transaction.atomic():
        alloc = RefundAllocation.objects.select_for_update().select_related("case").get(pk=allocation.pk)
        if alloc.status not in (A.PROPOSED, A.APPROVED):
            raise CaseRefused("TOO_LATE", "A submitted refund can't be cancelled here.")
        alloc.status, alloc.note = A.CANCELLED, note
        alloc.save(update_fields=["status", "note"])
        event(alloc.case, "refund_allocation_cancelled", actor=actor, role="finance_maker", reason=note,
              allocation=alloc.pk)
        sync_financial_status(alloc.case)
    return alloc


# ── Stripe refunds ────────────────────────────────────────────────────────


def refund_problems(payment: CheckoutPayment, refund: dict) -> list[str]:
    """Why this Stripe Refund can't be recorded against this order (no side effects)."""
    problems = []
    pinned = payment.stripe_payment_intent_id or ""
    if not pinned:
        problems.append("The order has no payment pinned to it.")
    elif _id(refund.get("payment_intent")) != pinned:
        problems.append("The refund belongs to a different payment, not this order's own payment.")
    if str(refund.get("currency") or "").lower() != str(payment.currency or "").lower():
        problems.append(f"The refund is in {refund.get('currency')!r}; the order is in {payment.currency!r}.")
    try:
        amount = int(refund.get("amount"))
        if amount <= 0:
            raise ValueError
    except (TypeError, ValueError):
        problems.append("Stripe did not report a positive refund amount.")
    if refund.get("status") not in SR.values:
        problems.append(f"Unknown refund status {refund.get('status')!r}.")
    return problems


def _recorded_total(payment_id: int, exclude_refund_id: str = "") -> int:
    """Live refunds already on this order: Stripe refund rows, plus manual-register
    entries (Q7) for refunds that have no Stripe refund row (never counted twice)."""
    qs = StripeRefund.objects.filter(payment_id=payment_id, status__in=LIVE_REFUND)
    manual = ManualRefundEntry.objects.filter(
        payment_id=payment_id, status__in=ManualRefundEntry.LIVE, stripe_status__in=LIVE_REFUND,
    ).exclude(refund_id__in=StripeRefund.objects.filter(payment_id=payment_id).values("refund_id"))
    if exclude_refund_id:
        qs = qs.exclude(refund_id=exclude_refund_id)
        manual = manual.exclude(refund_id=exclude_refund_id)
    return (qs.aggregate(n=Sum("amount_pence"))["n"] or 0) + (manual.aggregate(n=Sum("amount_pence"))["n"] or 0)


def _upsert(payment: CheckoutPayment, refund: dict, *, case=None, actor=None, event_id: str = "") -> StripeRefund:
    created = refund.get("created")
    row = StripeRefund.objects.select_for_update().filter(refund_id=refund["id"]).first()
    if row is None:
        row = StripeRefund(refund_id=refund["id"], payment=payment)
    row.payment_intent_id = _id(refund.get("payment_intent"))
    row.charge_id = _id(refund.get("charge"))
    row.amount_pence = int(refund.get("amount") or 0)
    row.currency = str(refund.get("currency") or "").lower()
    row.status = refund.get("status")
    row.failure_reason = str(refund.get("failure_reason") or "")[:120]
    if created and row.stripe_created_at is None:
        row.stripe_created_at = datetime.fromtimestamp(int(created), tz=dt_timezone.utc)
    if case is not None and row.case_id is None:
        row.case = case
    if actor is not None and row.recorded_by_id is None:
        row.recorded_by = actor
    if event_id:
        row.last_event_id = event_id
    row.save()
    return row


_ALLOC_FROM_REFUND = {
    SR.PENDING: A.SUBMITTED, SR.REQUIRES_ACTION: A.SUBMITTED, SR.SUCCEEDED: A.SUCCEEDED,
    SR.FAILED: A.FAILED, SR.CANCELED: A.FAILED,
}


def _propagate(row: StripeRefund) -> None:
    target = _ALLOC_FROM_REFUND.get(row.status)
    if target is None:
        return
    for alloc in RefundAllocation.objects.select_for_update().filter(stripe_refund=row).exclude(status=target):
        alloc.status = target
        alloc.save(update_fields=["status"])
    if row.case_id:
        sync_financial_status(row.case)


def record_stripe_refund(case: ReturnCase, *, actor, refund_id: str, allocations) -> StripeRefund:
    """Finance links a manual Stripe refund to APPROVED allocations of this case."""
    _require_enabled()
    _require(actor, RECORD_PERM)
    allocations = list(allocations)
    refund_id = (refund_id or "").strip()
    if not refund_id.startswith("re_"):
        raise CaseRefused("BAD_INPUT", "Give the Stripe refund ID (re_…).")
    refund = payment_verification.retrieve_refund(refund_id)  # raises StripeUnavailable
    with transaction.atomic():
        locked = ReturnCase.objects.select_for_update().select_related("payment").get(pk=case.pk)
        CheckoutPayment.objects.select_for_update().get(pk=locked.payment_id)
        if actor.pk == locked.decided_by_id:
            raise CaseRefused("SAME_PERSON", "The assessor can't record the refund.")
        problems = refund_problems(locked.payment, refund)
        allocs = list(RefundAllocation.objects.select_for_update().filter(
            pk__in=[a.pk for a in allocations], case=locked))
        if not allocs or len(allocs) != len(allocations):
            problems.append("Choose this case's approved refund amounts.")
        if any(a.status != A.APPROVED or a.stripe_refund_id for a in allocs):
            problems.append("Every amount must be approved by the Finance checker and not yet linked.")
        if allocs and int(refund.get("amount") or 0) != sum(a.amount_pence for a in allocs):
            problems.append("The Stripe refund amount does not equal the approved amounts.")
        existing = StripeRefund.objects.filter(refund_id=refund_id).first()
        if existing is not None and existing.case_id not in (None, locked.pk):
            problems.append("This Stripe refund is already recorded on another case.")
        if ManualRefundEntry.objects.filter(refund_id=refund_id).exclude(
                status=ManualRefundEntry.Status.VOIDED).exists():
            problems.append("This Stripe refund is already in the manual refund register.")
        if _recorded_total(locked.payment_id, refund_id) + int(refund.get("amount") or 0) \
                > locked.payment.amount_pence:
            problems.append("Recorded refunds would exceed what the order was charged.")
        if problems:
            # The refusal is kept as audit: committed here, raised after the transaction.
            event(locked, "refund_record_refused", actor=actor, role="finance", reason="; ".join(problems),
                  refund_id=refund_id)
        else:
            row = _upsert(locked.payment, refund, case=locked, actor=actor)
            for alloc in allocs:
                alloc.stripe_refund, alloc.status = row, A.SUBMITTED
                alloc.save(update_fields=["stripe_refund", "status"])
            event(locked, "refund_recorded", actor=actor, role="finance", refund_id=refund_id,
                  amount=row.amount_pence, stripe_status=row.status)
            _propagate(row)
    if problems:
        raise CaseRefused("REFUND_MISMATCH", " ".join(problems))
    return row


def apply_stripe_refund(refund: dict, *, event_id: str = "") -> StripeRefund | None:
    """From a verified refund.* webhook, with `refund` RETRIEVED from Stripe.

    Safe on replay and out-of-order delivery: the row always takes Stripe's
    current state. Refunds not on a checkout order are ignored.
    """
    payment = CheckoutPayment.objects.filter(
        stripe_payment_intent_id=_id(refund.get("payment_intent")) or "-").first()
    if payment is None:
        return None
    problems = refund_problems(payment, refund)
    if problems:
        logger.warning("Stripe refund %s not applied to %s: %s", refund.get("id"), payment.order_ref,
                       "; ".join(problems))
        return None
    with transaction.atomic():
        CheckoutPayment.objects.select_for_update().get(pk=payment.pk)
        if refund.get("status") in LIVE_REFUND and \
                _recorded_total(payment.pk, refund["id"]) + int(refund["amount"]) > payment.amount_pence:
            logger.error("Stripe refund %s would exceed the charge on %s: needs Finance reconciliation",
                         refund.get("id"), payment.order_ref)
        row = _upsert(payment, refund, event_id=event_id)
        _propagate(row)
        if row.case_id is None:
            logger.info("Stripe refund %s on %s is not linked to a return case yet", row.refund_id,
                        payment.order_ref)
    return row


def sync_financial_status(case: ReturnCase) -> str:
    allocs = list(RefundAllocation.objects.filter(case=case).exclude(status=A.CANCELLED))
    statuses = {a.status for a in allocs}
    if not allocs:
        from .refund_register import financial_status as register_status  # refund_register imports this module
        new = register_status(case) or F.NONE
    elif statuses == {A.PROPOSED}:
        new = F.NONE
    elif A.SUBMITTED in statuses:
        new = F.PENDING
    elif statuses == {A.SUCCEEDED}:
        new = F.SUCCEEDED
    elif A.SUCCEEDED in statuses:
        new = F.PARTIALLY_REFUNDED
    elif A.FAILED in statuses:
        new = F.FAILED
    else:
        new = F.APPROVED
    if case.financial_status != new:
        before = case.financial_status
        ReturnCase.objects.filter(pk=case.pk).update(financial_status=new, updated_at=timezone.now())
        case.financial_status = new
        event(case, "financial", from_status=before, to_status=new)
    return new
