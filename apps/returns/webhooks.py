"""Stripe refund events on the checkout webhook (Returns Addendum v1.1 Q13).

Called by apps/orders/views.checkout_webhook AFTER it has verified the
signature against the raw body and checked the event ID was not handled
before (StripeWebhookEvent). Here:

* refund.created / refund.updated / refund.failed — the Refund is RETRIEVED
  from Stripe server-side (the event body is only a prompt), pinned to the
  order's own PaymentIntent, currency and cumulative cap checked, and stored
  with Stripe's current status. Replays and out-of-order deliveries simply
  re-apply Stripe's current state.
* charge.refunded — supplemental charge-level reconciliation only: it never
  marks a return or allocation refunded; a mismatch is logged for Finance.

Raises StripeUnavailable when Stripe can't be asked, so the caller returns
503 and Stripe retries.
"""

from __future__ import annotations

import logging

from django.db.models import Sum

from apps.orders import payment_verification

logger = logging.getLogger("apps.returns")

REFUND_EVENTS = ("refund.created", "refund.updated", "refund.failed")
RECONCILE_EVENTS = ("charge.refunded",)
EVENT_TYPES = REFUND_EVENTS + RECONCILE_EVENTS


def _id(value) -> str:
    return str(value.get("id") or "") if isinstance(value, dict) else str(value or "")


def handle(event: dict) -> str:
    """Process one verified event. Returns the order reference involved (or "")."""
    from apps.orders.models import CheckoutPayment

    from .models import StripeRefund
    from .services import refunds

    etype = event.get("type") or ""
    obj = (event.get("data") or {}).get("object") or {}

    if etype in REFUND_EVENTS:
        refund_id = _id(obj)
        if not refund_id:
            return ""
        refund = payment_verification.retrieve_refund(refund_id)
        row = refunds.apply_stripe_refund(refund, event_id=event.get("id") or "")
        return row.payment.order_ref if row is not None else ""

    if etype in RECONCILE_EVENTS:
        payment = CheckoutPayment.objects.filter(stripe_payment_intent_id=_id(obj.get("payment_intent")) or "-").first()
        if payment is None:
            return ""
        ours = (StripeRefund.objects.filter(payment=payment, status=StripeRefund.Status.SUCCEEDED)
                .aggregate(n=Sum("amount_pence"))["n"] or 0)
        theirs = int(obj.get("amount_refunded") or 0)
        if theirs != ours:
            logger.warning("Refund reconciliation for %s: Stripe charge shows %s refunded, returns records %s "
                           "succeeded (refunds outside returns, or events still arriving)",
                           payment.order_ref, theirs, ours)
        return payment.order_ref
    return ""
