"""Temporary controlled register of manual refunds (Returns CTO Addendum v1.1 Q7).

While RETURNS_REFUND_RECORDING_ENABLED is off, Finance refunds customers by
hand in the Stripe dashboard. This register is where those refunds are
written down, with the same controls the full flow will have:

    Operations assessor  — upholds the claim (services/cases.py)
    Finance maker        — `enter`: names the Stripe refund (re_…) and types
                           the amount; the refund is retrieved from Stripe and
                           must belong to the order's own payment, be in the
                           order currency, match the typed amount and stay
                           within what was paid for the case and the order
    Finance checker      — `check` (or `query`): a different person again;
                           Stripe is asked again at check time

Stripe's own status is kept (never charge.refunded alone, Q13) and can be
re-read with `refresh`. The statutory refund deadline at entry time is kept
with each entry, together with whether the refund was made after it.

Only CHECKED entries whose Stripe refund succeeded can make a case
"Refunded", which is what lets a REFUND case close.

The register is open only while refund recording is OFF. Once it is
switched on, new refunds go through allocations (services/refunds.py), the
same Stripe refund can never be recorded twice across the two, and existing
entries can still be checked, queried, voided and refreshed so the backlog
can be finished.
"""

from __future__ import annotations

from datetime import datetime, timezone as dt_timezone

from django.db import transaction
from django.utils import timezone

from apps.orders import payment_verification
from apps.orders.models import CheckoutPayment, OrderItem

from ..models import ManualRefundEntry, ReturnCase, StripeRefund
from . import deadlines, refunds
from .cases import CaseRefused, _require, _staff, event

M = ManualRefundEntry.Status
F = ReturnCase.Financial
SR = StripeRefund.Status
EN = ReturnCase.Entitlement

ENTERABLE_STRIPE = (SR.PENDING, SR.REQUIRES_ACTION, SR.SUCCEEDED)
REFUND_DUE_RULES = ("cancellation_refund_due", "rejection_refund_due")


def is_open() -> bool:
    return not refunds.enabled()


def _stripe_created(refund: dict):
    created = refund.get("created")
    return datetime.fromtimestamp(int(created), tz=dt_timezone.utc) if created else None


def _refund_id(raw) -> str:
    refund_id = (raw or "").strip()
    if not refund_id.startswith("re_") or len(refund_id) > 255:
        raise CaseRefused("BAD_INPUT", "Give the Stripe refund ID (re_…).")
    return refund_id


def _live(qs):
    return qs.filter(status__in=ManualRefundEntry.LIVE, stripe_status__in=refunds.LIVE_REFUND)


# ── caps ─────────────────────────────────────────────────────────────────


def case_cap(case: ReturnCase) -> int:
    """Pence this case may be refunded in total: the paid share of the returned
    units, plus the original delivery only if every device in the order is
    being returned (same rule as allocations, Q11)."""
    total = sum(refunds.suggested_item_amount(ri) for ri in case.items.select_related("order_item"))
    if refunds._whole_order_returned(case.payment):
        total += sum(OrderItem.objects.filter(payment=case.payment, kind=OrderItem.Kind.PRODUCT)
                     .values_list("delivery_pence", flat=True))
    return total


def case_registered(case: ReturnCase) -> int:
    return sum(_live(ManualRefundEntry.objects.filter(case=case)).values_list("amount_pence", flat=True))


def case_remaining(case: ReturnCase) -> int:
    return max(case_cap(case) - case_registered(case), 0)


# ── deadline ─────────────────────────────────────────────────────────────


def refund_due(case: ReturnCase):
    """(due date, rule name) of the statutory refund deadline, or (None, "") if not computable."""
    for d in deadlines.for_case(case):
        if d.name in REFUND_DUE_RULES and d.state == deadlines.COMPUTED and d.due:
            return d.due, d.name
    return None, ""


def _late(due_on, refunded_at):
    if due_on is None or refunded_at is None:
        return None
    return deadlines.uk_date(refunded_at) > due_on


# ── case money status ────────────────────────────────────────────────────


def financial_status(case: ReturnCase) -> str | None:
    """The case's refund status from the register, or None if it has no live entries."""
    entries = list(ManualRefundEntry.objects.filter(case=case, status__in=ManualRefundEntry.LIVE))
    if not entries:
        return None
    stripe = {e.stripe_status for e in entries}
    if stripe & {SR.FAILED, SR.CANCELED}:
        return F.FAILED
    if any(e.status != M.CHECKED for e in entries) or stripe != {SR.SUCCEEDED}:
        return F.PENDING
    return F.SUCCEEDED if any(e.completes_case for e in entries) else F.PARTIALLY_REFUNDED


# ── actions ──────────────────────────────────────────────────────────────


def enter(case: ReturnCase, *, actor, refund_id: str, amount_pence: int, basis: str,
          completes_case: bool = True) -> ManualRefundEntry:
    """Finance maker writes down a refund already made by hand in Stripe."""
    if not is_open():
        raise CaseRefused("REGISTER_CLOSED", "Refund recording is switched on: link the refund to approved "
                                             "allocations instead of the manual register.")
    _require(actor, refunds.MAKER_PERM)
    refund_id = _refund_id(refund_id)
    if not (basis or "").strip():
        raise CaseRefused("BASIS_REQUIRED", "Explain how the amount was worked out.")
    try:
        typed = int(amount_pence)
    except (TypeError, ValueError):
        raise CaseRefused("BAD_AMOUNT", "Type the refunded amount in pence.")
    if typed <= 0:
        raise CaseRefused("BAD_AMOUNT", "The amount must be positive.")

    refund = payment_verification.retrieve_refund(refund_id)  # raises StripeUnavailable; nothing changed
    with transaction.atomic():
        locked = ReturnCase.objects.select_for_update().select_related("payment").get(pk=case.pk)
        CheckoutPayment.objects.select_for_update().get(pk=locked.payment_id)
        if locked.entitlement not in (EN.UPHELD, EN.PARTIALLY_UPHELD):
            raise CaseRefused("NOT_UPHELD", "Refunds need an upheld decision by the Operations assessor.")
        if actor.pk == locked.decided_by_id:
            raise CaseRefused("SAME_PERSON", "The Finance maker must not be the assessor.")

        problems = refunds.refund_problems(locked.payment, refund)
        amount = int(refund.get("amount") or 0)
        if refund.get("status") not in ENTERABLE_STRIPE:
            problems.append(f"Stripe reports this refund as {refund.get('status')!r}; only a live refund "
                            "can be entered.")
        if amount and typed != amount:
            problems.append(f"The typed amount ({typed}p) does not match Stripe ({amount}p).")
        if StripeRefund.objects.filter(refund_id=refund_id).exclude(case__isnull=True).exists():
            problems.append("This Stripe refund is already recorded through the refund flow.")
        if ManualRefundEntry.objects.filter(refund_id=refund_id).exclude(status=M.VOIDED).exists():
            problems.append("This Stripe refund is already in the register.")
        remaining = case_remaining(locked)
        if amount > remaining:
            problems.append(f"That is more than remains refundable for this case ({remaining}p).")
        if refunds._recorded_total(locked.payment_id, refund_id) + amount > locked.payment.amount_pence:
            problems.append("Refunds would exceed what the order was charged.")
        if problems:
            # The refusal is kept as audit: committed here, raised after the transaction.
            event(locked, "manual_refund_refused", actor=actor, role="finance_maker", reason="; ".join(problems),
                  refund_id=refund_id)
        else:
            refunded_at = _stripe_created(refund)
            due_on, due_rule = refund_due(locked)
            entry = ManualRefundEntry.objects.create(
                case=locked, payment=locked.payment, refund_id=refund_id,
                payment_intent_id=refunds._id(refund.get("payment_intent")), amount_pence=amount,
                currency=str(refund.get("currency") or "").lower(), stripe_created_at=refunded_at,
                stripe_status=refund.get("status"),
                stripe_failure_reason=str(refund.get("failure_reason") or "")[:120],
                stripe_checked_at=timezone.now(), basis=basis.strip(), completes_case=bool(completes_case),
                due_on=due_on, due_rule=due_rule, paid_late=_late(due_on, refunded_at), entered_by=actor,
            )
            event(locked, "manual_refund_entered", actor=actor, role="finance_maker", reason=entry.basis,
                  entry=entry.reference, refund_id=refund_id, amount=amount, stripe_status=entry.stripe_status,
                  paid_late=entry.paid_late)
            refunds.sync_financial_status(locked)
    if problems:
        raise CaseRefused("REFUND_MISMATCH", " ".join(problems))
    return entry


def _locked_entry(entry: ManualRefundEntry) -> ManualRefundEntry:
    return ManualRefundEntry.objects.select_for_update().select_related("case", "payment").get(pk=entry.pk)


def _apply_stripe(entry: ManualRefundEntry, refund: dict) -> list[str]:
    """Copy Stripe's current status onto the entry; return anything that no longer fits."""
    problems = refunds.refund_problems(entry.payment, refund)
    if refund.get("id") != entry.refund_id:
        problems.append("Stripe returned a different refund.")
    if int(refund.get("amount") or 0) != entry.amount_pence:
        problems.append("Stripe now reports a different amount.")
    if refund.get("status") in SR.values:
        entry.stripe_status = refund["status"]
    entry.stripe_failure_reason = str(refund.get("failure_reason") or "")[:120]
    entry.stripe_checked_at = timezone.now()
    entry.save(update_fields=["stripe_status", "stripe_failure_reason", "stripe_checked_at"])
    return problems


def check(entry: ManualRefundEntry, *, actor, note: str = "") -> ManualRefundEntry:
    """Finance checker: a different person from the maker and the assessor."""
    _require(actor, refunds.CHECKER_PERM)
    refund = payment_verification.retrieve_refund(entry.refund_id)
    with transaction.atomic():
        e = _locked_entry(entry)
        if e.status != M.ENTERED:
            raise CaseRefused("NOT_ENTERED", "Only an entry awaiting its check can be checked.")
        if actor.pk in (e.entered_by_id, e.case.decided_by_id):
            raise CaseRefused("SAME_PERSON", "The checker must differ from the maker and the assessor.")
        problems = _apply_stripe(e, refund)
        if e.stripe_status in (SR.FAILED, SR.CANCELED):
            problems.append(f"Stripe reports the refund as {e.stripe_status}.")
        if problems:
            # Stripe's new status and the refusal are kept: committed here, raised after the transaction.
            event(e.case, "manual_refund_check_refused", actor=actor, role="finance_checker",
                  reason="; ".join(problems), entry=e.reference)
        else:
            e.status, e.checked_by, e.checked_at = M.CHECKED, actor, timezone.now()
            e.check_note = (note or "").strip()
            e.save(update_fields=["status", "checked_by", "checked_at", "check_note"])
            event(e.case, "manual_refund_checked", actor=actor, role="finance_checker", reason=e.check_note,
                  entry=e.reference, stripe_status=e.stripe_status)
        refunds.sync_financial_status(e.case)
    if problems:
        raise CaseRefused("REFUND_MISMATCH", " ".join(problems) + " Query the entry instead.")
    return e


def query(entry: ManualRefundEntry, *, actor, note: str) -> ManualRefundEntry:
    """Checker sends an entry back to the maker with a reason (the maker then voids or it is re-checked)."""
    _require(actor, refunds.CHECKER_PERM)
    if not (note or "").strip():
        raise CaseRefused("NOTE_REQUIRED", "Say what is wrong with the entry.")
    with transaction.atomic():
        e = _locked_entry(entry)
        if e.status != M.ENTERED:
            raise CaseRefused("NOT_ENTERED", "Only an entry awaiting its check can be queried.")
        if actor.pk == e.entered_by_id:
            raise CaseRefused("SAME_PERSON", "The maker can't query their own entry.")
        e.status, e.checked_by, e.checked_at, e.check_note = M.QUERIED, actor, timezone.now(), note.strip()
        e.save(update_fields=["status", "checked_by", "checked_at", "check_note"])
        event(e.case, "manual_refund_queried", actor=actor, role="finance_checker", reason=e.check_note,
              entry=e.reference)
    return e


def resubmit(entry: ManualRefundEntry, *, actor, note: str) -> ManualRefundEntry:
    """Maker answers a query; the entry goes back for checking (details stay as entered)."""
    _require(actor, refunds.MAKER_PERM)
    if not (note or "").strip():
        raise CaseRefused("NOTE_REQUIRED", "Answer the checker's query.")
    with transaction.atomic():
        e = _locked_entry(entry)
        if e.status != M.QUERIED:
            raise CaseRefused("NOT_QUERIED", "Only a queried entry can be sent back for checking.")
        e.status = M.ENTERED
        e.save(update_fields=["status"])
        event(e.case, "manual_refund_resubmitted", actor=actor, role="finance_maker", reason=note.strip(),
              entry=e.reference)
    return e


def void(entry: ManualRefundEntry, *, actor, reason: str) -> ManualRefundEntry:
    """Take back an entry made in error (before it is checked). It stays in the register."""
    _require(actor, refunds.MAKER_PERM)
    if not (reason or "").strip():
        raise CaseRefused("REASON_REQUIRED", "Say why the entry is void.")
    with transaction.atomic():
        e = _locked_entry(entry)
        if e.status not in (M.ENTERED, M.QUERIED):
            raise CaseRefused("TOO_LATE", "A checked entry can't be voided; raise it with the Finance lead.")
        e.status, e.voided_by, e.voided_at, e.void_reason = M.VOIDED, actor, timezone.now(), reason.strip()
        e.save(update_fields=["status", "voided_by", "voided_at", "void_reason"])
        event(e.case, "manual_refund_voided", actor=actor, role="finance_maker", reason=e.void_reason,
              entry=e.reference)
        refunds.sync_financial_status(e.case)
    return e


def refresh(entry: ManualRefundEntry, *, actor) -> ManualRefundEntry:
    """Re-read the refund's status from Stripe (e.g. pending → succeeded or failed)."""
    if not (_staff(actor, refunds.MAKER_PERM) or _staff(actor, refunds.CHECKER_PERM)):
        raise CaseRefused("NOT_AUTHORISED", "You don't have permission for this returns action.")
    refund = payment_verification.retrieve_refund(entry.refund_id)
    with transaction.atomic():
        e = _locked_entry(entry)
        before = e.stripe_status
        problems = _apply_stripe(e, refund)
        if problems:
            event(e.case, "manual_refund_mismatch", actor=actor, role="finance", reason="; ".join(problems),
                  entry=e.reference)
        if e.stripe_status != before:
            event(e.case, "manual_refund_stripe_status", actor=actor, role="finance", entry=e.reference,
                  from_status=before, to_status=e.stripe_status)
        refunds.sync_financial_status(e.case)
    return e
