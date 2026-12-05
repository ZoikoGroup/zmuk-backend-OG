"""Is this website checkout really paid? (CTO directive v1.3, U4/G1)

The ONE place that may mark a `CheckoutPayment` paid. The Stripe webhook, the
safety job (`manage.py verify_pending_payments`) and SIM fulfilment all use it;
the browser never can (`checkout/confirm/` is read-only).

An order counts as paid only when Stripe, asked directly about the
PaymentIntent the server pinned to that order at creation, says:

    * it is that exact intent, and its metadata names this order;
    * it is in the same mode as our key (a test payment never pays a live order);
    * status "succeeded", with amount AND amount_received equal to the order
      total, in the order's currency (GBP);
    * its charge is neither refunded (fully or partly) nor disputed.

Anything else is refused and the reason kept on the payment
(`payment_check_error`). Metadata corroborates; the database binding decides.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

import stripe
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from core.stripe_compat import to_plain

from .models import CheckoutPayment

logger = logging.getLogger("apps.orders")

OK = "OK"
ALREADY_PROCESSED = "ALREADY_PROCESSED"
NO_PINNED_INTENT = "NO_PINNED_INTENT"
INTENT_MISMATCH = "INTENT_MISMATCH"
ORDER_MISMATCH = "ORDER_MISMATCH"
MODE_MISMATCH = "MODE_MISMATCH"
NOT_SUCCEEDED = "NOT_SUCCEEDED"
CURRENCY_MISMATCH = "CURRENCY_MISMATCH"
AMOUNT_MISMATCH = "AMOUNT_MISMATCH"
CHARGE_UNKNOWN = "CHARGE_UNKNOWN"
REFUNDED = "REFUNDED"
DISPUTED = "DISPUTED"


class StripeUnavailable(Exception):
    """Stripe could not be asked (not configured, network, API error). Nothing
    was decided: try again later."""


@dataclass(frozen=True)
class Verdict:
    ok: bool
    code: str
    detail: str = ""

    def __str__(self):
        return f"{self.code}: {self.detail}" if self.detail else self.code


def _refuse(code: str, detail: str) -> Verdict:
    return Verdict(False, code, detail)


def expected_livemode() -> bool | None:
    """True for a live key, False for a test key, None if it can't be told."""
    key = getattr(settings, "STRIPE_SECRET_KEY", "") or ""
    if key.startswith(("sk_live_", "rk_live_")):
        return True
    if key.startswith(("sk_test_", "rk_test_")):
        return False
    return None


def retrieve_intent(intent_id: str) -> dict:
    """The PaymentIntent from Stripe, with its latest charge expanded."""
    key = getattr(settings, "STRIPE_SECRET_KEY", "") or ""
    if not key:
        raise StripeUnavailable("Payments are not configured.")
    stripe.api_key = key
    try:
        return to_plain(stripe.PaymentIntent.retrieve(intent_id, expand=["latest_charge"])) or {}
    except Exception as exc:
        raise StripeUnavailable(type(exc).__name__) from exc


def retrieve_refund(refund_id: str) -> dict:
    """A Refund from Stripe (for the two-person slot release)."""
    key = getattr(settings, "STRIPE_SECRET_KEY", "") or ""
    if not key:
        raise StripeUnavailable("Payments are not configured.")
    stripe.api_key = key
    try:
        return to_plain(stripe.Refund.retrieve(refund_id)) or {}
    except Exception as exc:
        raise StripeUnavailable(type(exc).__name__) from exc


def check_intent(payment: CheckoutPayment, intent: dict) -> Verdict:
    """Compare a PaymentIntent from Stripe with the order. No side effects."""
    pinned = payment.stripe_payment_intent_id or ""
    if not pinned:
        return _refuse(NO_PINNED_INTENT, "The order has no payment pinned to it.")
    if (intent.get("id") or "") != pinned:
        return _refuse(INTENT_MISMATCH, "The payment is not the one created for this order.")
    if ((intent.get("metadata") or {}).get("order_ref") or "") != payment.order_ref:
        return _refuse(ORDER_MISMATCH, "The payment names a different order.")

    mode = expected_livemode()
    if mode is None or bool(intent.get("livemode")) is not mode:
        return _refuse(MODE_MISMATCH, "The payment's live/test mode does not match ours.")

    if intent.get("status") != "succeeded":
        return _refuse(NOT_SUCCEEDED, f"Payment status is {intent.get('status')!r}.")

    if str(intent.get("currency") or "").lower() != str(payment.currency or "").lower():
        return _refuse(CURRENCY_MISMATCH, f"Paid in {intent.get('currency')!r}, order is in {payment.currency!r}.")

    expected = int(payment.amount_pence)
    try:
        amount = int(intent.get("amount"))
        received = int(intent.get("amount_received"))
    except (TypeError, ValueError):
        return _refuse(AMOUNT_MISMATCH, "Stripe did not report the amounts.")
    if amount != expected or received != expected:
        return _refuse(AMOUNT_MISMATCH, f"Received {received} of {amount}, order total is {expected} (minor units).")

    charge = intent.get("latest_charge")
    if not isinstance(charge, dict):
        return _refuse(CHARGE_UNKNOWN, "The charge could not be checked for refunds or disputes.")
    if charge.get("disputed"):
        return _refuse(DISPUTED, "The charge is disputed.")
    if charge.get("refunded") or int(charge.get("amount_refunded") or 0) > 0:
        return _refuse(REFUNDED, "The charge has been refunded (fully or partly).")

    return Verdict(True, OK)


def verify(payment: CheckoutPayment) -> Verdict:
    """Ask Stripe about the payment pinned to `payment` and check it.

    Raises `StripeUnavailable` when Stripe can't be reached.
    """
    if not payment.stripe_payment_intent_id:
        return _refuse(NO_PINNED_INTENT, "The order has no payment pinned to it.")
    return check_intent(payment, retrieve_intent(payment.stripe_payment_intent_id))


def record_refusal(payment: CheckoutPayment, verdict: Verdict, source: str) -> None:
    CheckoutPayment.objects.filter(pk=payment.pk).update(
        payment_check_error=str(verdict)[:1000], updated_at=timezone.now(),
    )
    payment.payment_check_error = str(verdict)[:1000]
    # "Not paid (yet)" is normal for abandoned checkouts; anything else is not.
    log = logger.info if verdict.code == NOT_SUCCEEDED else logger.warning
    log("Payment check refused %s (%s): %s", payment.order_ref, source, verdict.code)


def confirm_paid(payment_pk: int, source: str) -> Verdict:
    """Mark the checkout paid if — and only if — Stripe confirms it, then
    create its order rows and start fulfilment (`_process_checkout_payment`).

    Safe to call repeatedly and concurrently: the row lock and the
    `processed` flag mean one order, one receipt and one SIM activation.
    Raises `StripeUnavailable` when Stripe can't be reached.
    """
    payment = CheckoutPayment.objects.get(pk=payment_pk)
    if payment.processed:
        return Verdict(True, ALREADY_PROCESSED)

    verdict = verify(payment)
    if not verdict.ok:
        record_refusal(payment, verdict, source)
        return verdict

    with transaction.atomic():
        locked = CheckoutPayment.objects.select_for_update().get(pk=payment_pk)
        if locked.status != CheckoutPayment.STATUS_PAID:
            locked.status = CheckoutPayment.STATUS_PAID
        locked.payment_verified_at = timezone.now()
        locked.payment_check_error = ""
        locked.save(update_fields=["status", "payment_verified_at", "payment_check_error", "updated_at"])

    from .views import _process_checkout_payment  # views imports this module

    try:
        _process_checkout_payment(locked)
    except Exception:
        logger.exception("Paid order %s could not be processed (%s); needs manual review", locked.order_ref, source)
    logger.info("Payment confirmed for %s (%s)", locked.order_ref, source)
    return verdict
