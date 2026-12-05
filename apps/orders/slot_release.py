"""Two-person release of a refunded order's line slots (CTO Addendum V1.4).

§6.3: manual release of a held, never-activated order's slots is allowed,
"but only after Finance verifies the Stripe outcome and Operations
independently verifies no active or in-flight supplier provisioning".

§04 "Refunded, unfulfilled order": Finance confirms the PaymentIntent, charge
and refund IDs, order, amount/currency and refund status; Operations confirms
no Line active, no accepted/in-flight Transatel command and the order held;
"only then release the reservation via a named, audited action. If uncertain,
retain the hold and escalate."

§04 "Race safety": every predicate is checked again, with the order locked
(the same lock SIM fulfilment takes), at the moment of release.

Each step is done by a named staff user with its own permission, and the two
steps must be done by different people. Every step — including refused
attempts — is written to the audit trail (add_line LineEvent).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.add_line.services import capacity

from . import payment_verification
from .models import CheckoutPayment, LineSlotRelease

logger = logging.getLogger("apps.orders")

FINANCE_PERM = "orders.verify_slot_release_refund"
OPERATIONS_PERM = "orders.confirm_slot_release_operations"

# Audit kinds (add_line LineEvent).
FINANCE_VERIFIED = "slot_release_finance_verified"
RELEASED = "slot_release_released"
ESCALATED = "slot_release_escalated"
REFUSED = "slot_release_refused"


class ReleaseRefused(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message


@dataclass(frozen=True)
class OperationsConfirmation:
    """What the Operations person confirms, in their own name."""

    no_line_active: bool
    no_supplier_command: bool
    order_on_hold: bool
    supplier_check_reference: str
    note: str = ""


# ── helpers ──────────────────────────────────────────────────────────────


def _allowed(user, perm: str) -> bool:
    return bool(user is not None and user.is_authenticated and user.is_active and user.is_staff
                and user.has_perm(perm))


def _require(user, perm: str, step: str) -> None:
    if not _allowed(user, perm):
        raise ReleaseRefused("NOT_AUTHORISED", f"You don't have the {step} permission for releasing line slots.")


def _audit(kind: str, user, **detail) -> None:
    try:
        from apps.add_line.services import audit

        audit.record(kind, actor=user if getattr(user, "is_authenticated", False) else None, **detail)
    except Exception:
        logger.exception("Could not record %s for %s", kind, detail.get("order_ref"))


def _refused(user, step: str, order_ref: str, exc: ReleaseRefused) -> ReleaseRefused:
    _audit(REFUSED, user, step=step, order_ref=order_ref, code=exc.code, reason=exc.message[:500])
    return exc


def _id(value) -> str:
    """A Stripe reference that may be a plain ID or an expanded object."""
    if isinstance(value, dict):
        return str(value.get("id") or "")
    return str(value or "")


def held_slots(order_ref: str) -> int:
    return capacity.checkout_holds(order_ref).count()


def refund_problems(payment: CheckoutPayment, refund: dict) -> list[str]:
    """Why this Stripe refund does not prove the order was fully refunded."""
    problems = []
    pinned = payment.stripe_payment_intent_id or ""
    if not pinned:
        problems.append("The order has no payment pinned to it.")
    elif _id(refund.get("payment_intent")) != pinned:
        problems.append("The refund belongs to a different payment, not the one created for this order.")
    if refund.get("status") != "succeeded":
        problems.append(f"The refund status is {refund.get('status')!r}, not 'succeeded'.")
    if str(refund.get("currency") or "").lower() != str(payment.currency or "").lower():
        problems.append(f"The refund is in {refund.get('currency')!r}; the order is in {payment.currency!r}.")
    try:
        amount = int(refund.get("amount"))
    except (TypeError, ValueError):
        amount = None
    if amount != int(payment.amount_pence):
        problems.append(f"The refund is for {amount} but the order total is {payment.amount_pence} (minor units). "
                        "Only a full refund can release the order's slots.")
    return problems


def provisioning_blockers(payment: CheckoutPayment) -> list[str]:
    """Anything showing the order was (or may be being) provisioned."""
    from apps.add_line.models import CapacityHold, Line
    from apps.sims.models import Sim

    ref = payment.order_ref
    blockers = []
    if payment.sim_status in (CheckoutPayment.SIM_PROCESSING, CheckoutPayment.SIM_DONE,
                              CheckoutPayment.SIM_MANUAL):
        blockers.append(f"SIM activation for this order is '{payment.get_sim_status_display()}'.")
    if payment.status == CheckoutPayment.STATUS_PAID and payment.sim_status == CheckoutPayment.SIM_PENDING:
        blockers.append("The order is queued for SIM activation. Put it on hold first (Sim status: Needs review).")
    if Sim.objects.filter(order_reference=ref,
                          inventory__in=[Sim.Inventory.RESERVED, Sim.Inventory.ACTIVATED]).exists():
        blockers.append("A SIM is assigned to or activated for this order.")
    if Line.objects.filter(source_reference=ref, status__in=Line.CAPACITY_STATUSES).exists():
        blockers.append("A line from this order is on the account.")
    if CapacityHold.objects.filter(checkout_reference=ref, status=CapacityHold.Status.CONSUMED).exists():
        blockers.append("A slot from this order is already used by a line.")
    return blockers


def _verified_refund(payment: CheckoutPayment, refund_id: str) -> dict:
    """Ask Stripe about the refund and the order's own payment; raise if not proven."""
    try:
        refund = payment_verification.retrieve_refund(refund_id)
        intent = payment_verification.retrieve_intent(payment.stripe_payment_intent_id) \
            if payment.stripe_payment_intent_id else {}
    except payment_verification.StripeUnavailable as exc:
        raise ReleaseRefused("STRIPE_UNAVAILABLE",
                             f"Stripe could not confirm this refund ({exc}). Nothing was changed; try again.")
    problems = refund_problems(payment, refund)
    if intent and (_id(intent.get("id")) != payment.stripe_payment_intent_id
                   or ((intent.get("metadata") or {}).get("order_ref") or "") != payment.order_ref):
        problems.append("Stripe's payment does not name this order.")
    if _id(refund.get("id")) != refund_id:
        problems.append("Stripe returned a different refund.")
    if problems:
        raise ReleaseRefused("REFUND_NOT_VERIFIED", " ".join(problems))
    return refund


# ── step 1: Finance ──────────────────────────────────────────────────────


def finance_verify(user, order_ref: str, refund_id: str, note: str = "") -> LineSlotRelease:
    """Finance: prove with Stripe that the order was fully refunded."""
    order_ref, refund_id = (order_ref or "").strip(), (refund_id or "").strip()
    try:
        _require(user, FINANCE_PERM, "Finance")
        payment = CheckoutPayment.objects.filter(order_ref=order_ref).first()
        if payment is None:
            raise ReleaseRefused("ORDER_NOT_FOUND", f"No website order {order_ref!r}.")
        if not refund_id.startswith("re_"):
            raise ReleaseRefused("REFUND_ID_INVALID", "Enter the Stripe refund ID (it starts with re_).")
        held = held_slots(order_ref)
        if held < 1:
            raise ReleaseRefused("NOTHING_HELD", "This order holds no line slots, so there is nothing to release.")
        if LineSlotRelease.objects.filter(payment=payment).exclude(
                status=LineSlotRelease.Status.ESCALATED).exists():
            raise ReleaseRefused("ALREADY_STARTED", "A release for this order has already been started.")
        refund = _verified_refund(payment, refund_id)
        try:
            with transaction.atomic():
                record = LineSlotRelease.objects.create(
                    payment=payment, order_ref=order_ref, slots_held=held,
                    refund_id=refund_id, charge_id=_id(refund.get("charge")),
                    refund_amount_pence=int(refund.get("amount")),
                    refund_currency=str(refund.get("currency") or "").lower(),
                    finance_by=user, finance_at=timezone.now(), finance_note=note or "",
                )
        except IntegrityError:
            raise ReleaseRefused("ALREADY_STARTED", "A release for this order has already been started.")
    except ReleaseRefused as exc:
        raise _refused(user, "finance", order_ref, exc)

    _audit(FINANCE_VERIFIED, user, order_ref=order_ref, release_id=record.pk, refund_id=refund_id,
           charge_id=record.charge_id, amount=record.refund_amount_pence, currency=record.refund_currency,
           slots_held=held)
    logger.info("Slot release %s: Finance verified refund for %s", record.pk, order_ref)
    return record


# ── step 2: Operations ───────────────────────────────────────────────────


def operations_release(user, release_pk: int, confirmation: OperationsConfirmation) -> LineSlotRelease:
    """Operations: confirm nothing was provisioned, then release the slots in one locked step."""
    record = LineSlotRelease.objects.select_related("payment").filter(pk=release_pk).first()
    order_ref = record.order_ref if record else ""
    try:
        _require(user, OPERATIONS_PERM, "Operations")
        if record is None:
            raise ReleaseRefused("NOT_FOUND", "No such release.")
        if record.status != LineSlotRelease.Status.AWAITING_OPERATIONS:
            raise ReleaseRefused("NOT_AWAITING", f"This release is already '{record.get_status_display()}'.")
        if record.finance_by_id == user.pk:
            raise ReleaseRefused("SAME_PERSON",
                                 "The Operations check must be done by a different person from the Finance check.")
        reference = (confirmation.supplier_check_reference or "").strip()
        if not (confirmation.no_line_active and confirmation.no_supplier_command
                and confirmation.order_on_hold and reference):
            raise ReleaseRefused("NOT_CONFIRMED", "Confirm every check and give the Transatel/Auriga check reference.")

        # The refund could have failed since Finance checked it: ask again.
        _verified_refund(record.payment, record.refund_id)

        with transaction.atomic():
            payment = CheckoutPayment.objects.select_for_update().get(pk=record.payment_id)
            locked = LineSlotRelease.objects.select_for_update().get(pk=record.pk)
            if locked.status != LineSlotRelease.Status.AWAITING_OPERATIONS:
                raise ReleaseRefused("NOT_AWAITING", f"This release is already '{locked.get_status_display()}'.")
            blockers = provisioning_blockers(payment)
            if blockers:
                raise ReleaseRefused("PROVISIONED", "Slots kept: " + " ".join(blockers)
                                     + " Escalate if the order needs another resolution.")
            released = capacity.release_checkout_holds(payment.order_ref, f"refund_release_{locked.pk}")

            # Close the order so nothing can activate it later.
            if payment.status == CheckoutPayment.STATUS_PENDING:
                payment.status = CheckoutPayment.STATUS_FAILED
            payment.sim_status = CheckoutPayment.SIM_MANUAL
            payment.sim_last_error = (
                f"Refunded ({locked.refund_id}). Line slots released by two-person release #{locked.pk} "
                f"(Finance: {locked.finance_by.get_username()}, Operations: {user.get_username()}). "
                "Do not activate this order."
            )[:2000]
            payment.save(update_fields=["status", "sim_status", "sim_last_error", "updated_at"])

            locked.status = LineSlotRelease.Status.RELEASED
            locked.operations_by = user
            locked.operations_at = timezone.now()
            locked.supplier_check_reference = reference[:128]
            locked.operations_note = confirmation.note or ""
            locked.slots_released = released
            locked.save()
            _audit(RELEASED, user, order_ref=payment.order_ref, release_id=locked.pk,
                   refund_id=locked.refund_id, slots_released=released,
                   finance_by=locked.finance_by_id, supplier_check_reference=reference[:128])
    except ReleaseRefused as exc:
        raise _refused(user, "operations", order_ref, exc)

    logger.info("Slot release %s: %s slot(s) of %s released", locked.pk, released, locked.order_ref)
    return locked


# ── unclear: keep the slots and escalate ─────────────────────────────────


def escalate(user, release_pk: int, note: str) -> LineSlotRelease:
    """Finance or Operations: the case is unclear — keep the slots, alert the team."""
    record = LineSlotRelease.objects.filter(pk=release_pk).first()
    order_ref = record.order_ref if record else ""
    try:
        if not (_allowed(user, FINANCE_PERM) or _allowed(user, OPERATIONS_PERM)):
            raise ReleaseRefused("NOT_AUTHORISED", "You don't have a permission for releasing line slots.")
        if not (note or "").strip():
            raise ReleaseRefused("NOTE_REQUIRED", "Say why the release is being escalated.")
        with transaction.atomic():
            locked = LineSlotRelease.objects.select_for_update().filter(pk=release_pk).first()
            if locked is None or locked.status != LineSlotRelease.Status.AWAITING_OPERATIONS:
                raise ReleaseRefused("NOT_AWAITING", "Only a release awaiting Operations can be escalated.")
            locked.status = LineSlotRelease.Status.ESCALATED
            locked.escalated_by = user
            locked.escalated_at = timezone.now()
            locked.escalation_note = note.strip()
            locked.save()
            _audit(ESCALATED, user, order_ref=locked.order_ref, release_id=locked.pk, note=note.strip()[:500])
            transaction.on_commit(lambda: _alert_escalation(locked.order_ref, note.strip()))
    except ReleaseRefused as exc:
        raise _refused(user, "escalate", order_ref, exc)
    return locked


def _alert_escalation(order_ref: str, note: str) -> None:
    from core.notify import notify_team_of_slot_release_escalated

    notify_team_of_slot_release_escalated(order_ref, note)
