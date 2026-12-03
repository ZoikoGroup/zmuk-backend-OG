"""Five-line account limit at the website checkout.

CTO decision addendum "Five-Line Account Limit — Website Checkout & Multi-SIM
Baskets" (3 Dec 2026, clarifies V1.2 item 5.1):

  * A logged-in buyer's basket is checked BEFORE any payment is created. Every
    plan line in the basket is one mobile line (quantity counts); products
    such as phones or accessories do not count.
  * The whole basket is accepted or rejected — never a subset. If it does not
    fit, the buyer gets 409 LINE_LIMIT_EXCEEDED with their own counts.
  * Accepted baskets reserve their slots (apps/add_line/services/capacity.py,
    shared with Add a New Number) under the checkout's CHK-… reference.
  * A buyer's other unpaid checkouts (another tab, an abandoned attempt) are
    only freed when they are what blocks the new basket, and only once Stripe
    confirms their payment is cancelled. A payment that is processing or paid
    is never touched (addendum 02: no release while the outcome is uncertain).
  * Guests have no verified account to count against. Instead (section 03)
    a guest order may hold at most MAIN_CHECKOUT_GUEST_MAX_LINES SIM lines —
    a basket guard, not a per-person limit — and eSIMs need a login.

Switched by MAIN_CHECKOUT_LINE_CAP_ENABLED (+ optional canary account list);
the guest rules by MAIN_CHECKOUT_GUEST_LIMIT_ENABLED and
MAIN_CHECKOUT_ESIM_REQUIRES_LOGIN.
"""

from __future__ import annotations

import logging

import stripe
from django.conf import settings
from django.utils import timezone

from apps.add_line.services import capacity

from .models import CheckoutPayment
from .sim_fulfilment import sim_type_of

logger = logging.getLogger("apps.orders")

LIMIT_CODE = "LINE_LIMIT_EXCEEDED"
# Stripe states in which nothing has been charged and cancelling is allowed.
_CANCELLABLE = {"requires_payment_method", "requires_confirmation", "requires_action"}


class LineLimitExceeded(Exception):
    def __init__(self, usage: capacity.CapacityUsage, requested: int):
        super().__init__(f"Basket of {requested} line(s) does not fit ({usage.used}/{usage.limit}).")
        self.usage = usage
        self.requested = requested

    def as_dict(self) -> dict:
        message = customer_message(self.usage)
        return {
            "error": message,
            "code": LIMIT_CODE,
            "message": message,
            **self.usage.as_dict(),
            "requested": self.requested,
        }


def customer_message(usage: capacity.CapacityUsage) -> str:
    limit, occupied, remaining = usage.limit, usage.used, usage.remaining
    if remaining <= 0:
        return (
            f"Your account can have up to {limit} mobile lines and already has {occupied}, "
            "including any lines being set up, so we can't add another line right now. "
            "Please contact our support team if you need help."
        )
    lines = "line" if remaining == 1 else "lines"
    return (
        f"Your account can have up to {limit} mobile lines. You currently have {occupied}, "
        f"including any lines being set up. You can add {remaining} more {lines}. "
        "Please update your basket to continue."
    )


def _canary_ids() -> set[str]:
    raw = getattr(settings, "MAIN_CHECKOUT_LINE_CAP_USER_IDS", "") or ""
    return {part.strip() for part in raw.split(",") if part.strip()}


def enforced_for(user) -> bool:
    """Whether this checkout must pass the five-line check."""
    if not getattr(settings, "MAIN_CHECKOUT_LINE_CAP_ENABLED", False):
        return False
    if user is None or not user.is_authenticated:
        return False
    canary = _canary_ids()
    return not canary or str(user.pk) in canary


def lines_in_basket(priced_lines) -> int:
    """How many mobile lines a server-priced basket would add."""
    return sum(int(line.get("quantity") or 0) for line in priced_lines if line.get("type") == "plan")


# ── Guests (addendum 03) ─────────────────────────────────────────────────


class GuestBasketRefused(Exception):
    def __init__(self, code: str, message: str, http_status: int, **extra):
        super().__init__(message)
        self.code, self.message, self.http_status, self.extra = code, message, http_status, extra

    def as_dict(self) -> dict:
        return {"error": self.message, "code": self.code, "message": self.message, **self.extra}


def check_guest_basket(user, priced_lines) -> None:
    """Guest-only basket rules; raises `GuestBasketRefused`. Logged-in buyers pass.

    The quantity guard is NOT a per-person limit across orders (addendum 03):
    an anonymous order has no account to count against.
    """
    if user is not None and user.is_authenticated:
        return
    plans = [line for line in priced_lines if line.get("type") == "plan"]
    if getattr(settings, "MAIN_CHECKOUT_ESIM_REQUIRES_LOGIN", False) and any(
        sim_type_of(line) == "esim" for line in plans
    ):
        raise GuestBasketRefused(
            "LOGIN_REQUIRED",
            "Please log in or create an account to buy an eSIM. Physical SIMs can still be bought as a guest.",
            401,
            reason="esim",
        )
    if getattr(settings, "MAIN_CHECKOUT_GUEST_LIMIT_ENABLED", False):
        limit = settings.MAIN_CHECKOUT_GUEST_MAX_LINES
        count = lines_in_basket(plans)
        if count > limit:
            raise GuestBasketRefused(
                "GUEST_LINE_LIMIT_EXCEEDED",
                f"You can buy up to {limit} SIMs in one order as a guest. "
                "Please reduce the quantity in your basket to continue.",
                409,
                limit=limit,
                requested=count,
            )


def reserve(user, priced_lines, order_ref: str) -> int:
    """Reserve the basket's slots for `order_ref`, or raise `LineLimitExceeded`.

    Returns how many slots were reserved (0 when the check does not apply).
    """
    count = lines_in_basket(priced_lines)
    if count < 1 or not enforced_for(user):
        return 0
    try:
        capacity.reserve_for_checkout(user, count, order_ref)
        return count
    except capacity.CapacityExceeded:
        pass
    # Maybe the buyer's own unpaid checkouts (another tab, an earlier try)
    # hold the slots: free those that Stripe confirms are cancelled, then retry.
    if free_unpaid_checkouts(user, keep=order_ref):
        try:
            capacity.reserve_for_checkout(user, count, order_ref)
            return count
        except capacity.CapacityExceeded:
            pass
    raise LineLimitExceeded(capacity.get_usage(user), count)


def release(order_ref: str, reason: str) -> int:
    """Give back a checkout's slots — only when no payment can happen for it."""
    return capacity.release_checkout_holds(order_ref, reason)


# ── After payment: recheck before anything is sent to Transatel ──────────


def was_reserved(order_ref: str) -> bool:
    """Whether this checkout went through the five-line check at all."""
    return capacity.CapacityHold.objects.filter(checkout_reference=order_ref).exists()


def commit_slots(payment: CheckoutPayment) -> str:
    """Secure a paid checkout's slots. Returns "" if activation may go ahead,
    otherwise why it must not (addendum 04: paid but no confirmed slot → no
    supplier activation, hold for Operations).

    Checkouts that never reserved slots (guests, orders from before the limit
    was switched on) are left exactly as they were.
    """
    ref = payment.order_ref
    if not was_reserved(ref):
        return ""
    if payment.user_id is None:
        return "Line slots were reserved for this order but it has no account; ownership can't be confirmed."
    used_by_lines = capacity.CapacityHold.objects.filter(
        checkout_reference=ref, status=capacity.CapacityHold.Status.CONSUMED
    ).count()
    needed = lines_in_basket((payment.payload or {}).get("cart") or []) - used_by_lines
    if needed < 1:
        return ""
    try:
        capacity.secure_paid_checkout(payment.user, needed, ref)
    except capacity.CapacityExceeded as exc:
        usage = exc.usage
        return (
            f"Five-line limit: the account already has {usage.used} of {usage.limit} lines "
            f"(including lines being set up), so the {needed} paid line(s) in this order have no free slot. "
            "No SIM was sent to Transatel."
        )
    return ""


def hold_for_operations(payment: CheckoutPayment, reason: str) -> None:
    """Record and report a paid order held by the five-line check (no PII)."""
    from apps.add_line.services import audit
    from core.notify import notify_team_of_line_limit_hold

    audit.record("checkout_line_limit_hold", order_ref=payment.order_ref, reason=reason)
    logger.warning("Paid checkout %s held by the five-line limit: %s", payment.order_ref, reason)
    notify_team_of_line_limit_hold(payment.order_ref, reason)


# ── Giving slots back ────────────────────────────────────────────────────


def on_payment_cancelled(order_ref: str) -> int:
    """Stripe says the payment was cancelled: no charge can follow, so release."""
    return release(order_ref, "payment_cancelled")


def release_finished_checkouts(limit: int = 50) -> int:
    """Tidy up lapsed, unpaid checkout slots once their outcome is certain.

    Expired unpaid slots already stop counting; this marks them released, but
    only when Stripe confirms the payment was cancelled (or no order was ever
    created for them). Anything paid, processing or unclear is left alone.
    At most `limit` Stripe reads per run.
    """
    now = timezone.now()
    refs = list(
        capacity.CapacityHold.objects.filter(
            status=capacity.CapacityHold.Status.HELD, expires_at__lte=now
        ).exclude(checkout_reference="").values_list("checkout_reference", flat=True).distinct()[: limit * 2]
    )
    if not refs:
        return 0
    payments = {p.order_ref: p for p in CheckoutPayment.objects.filter(order_ref__in=refs)}
    key = getattr(settings, "STRIPE_SECRET_KEY", "") or ""
    released, reads = 0, 0
    for ref in refs:
        payment = payments.get(ref)
        if payment is None:
            # The reservation was made but the order row never was (the
            # request failed in between), so nothing can be paid for it.
            released += release(ref, "order_not_created")
            continue
        if payment.status == CheckoutPayment.STATUS_PAID or not payment.stripe_payment_intent_id or not key:
            continue
        if reads >= limit:
            break
        reads += 1
        stripe.api_key = key
        try:
            state = _status(stripe.PaymentIntent.retrieve(payment.stripe_payment_intent_id))
        except Exception:
            logger.warning("Could not read payment for checkout %s; keeping its line slots", ref)
            continue
        if state == "canceled":
            released += release(ref, "payment_cancelled")
    return released


def _status(intent) -> str:
    if isinstance(intent, dict):
        return str(intent.get("status") or "")
    return str(getattr(intent, "status", "") or "")


def free_unpaid_checkouts(user, keep: str) -> int:
    """Cancel the buyer's other unpaid checkouts that still hold slots.

    A slot is only given back once Stripe confirms the payment is cancelled
    (or never existed because intent creation failed and was recorded). Any
    doubt — Stripe unreachable, payment processing or paid — keeps the slot.
    Returns how many checkouts were freed.
    """
    refs = set(
        capacity.CapacityHold.objects.filter(
            owner=user, status=capacity.CapacityHold.Status.HELD
        ).exclude(checkout_reference__in=["", keep]).values_list("checkout_reference", flat=True)
    )
    if not refs:
        return 0

    key = getattr(settings, "STRIPE_SECRET_KEY", "") or ""
    freed = 0
    for payment in CheckoutPayment.objects.filter(order_ref__in=refs, user=user):
        if payment.status == CheckoutPayment.STATUS_PAID:
            continue
        intent_id = payment.stripe_payment_intent_id
        if not intent_id or not key:
            continue  # can't confirm the payment's outcome: keep the slots
        stripe.api_key = key
        try:
            intent = stripe.PaymentIntent.retrieve(intent_id)
            state = _status(intent)
            if state in _CANCELLABLE:
                state = _status(stripe.PaymentIntent.cancel(intent_id))
        except Exception:
            logger.warning("Could not cancel unpaid checkout %s; keeping its line slots", payment.order_ref)
            continue
        if state != "canceled":
            continue
        payment.status = CheckoutPayment.STATUS_FAILED
        payment.save(update_fields=["status", "updated_at"])
        release(payment.order_ref, "replaced_by_new_checkout")
        logger.info("Cancelled unpaid checkout %s to free line slots for a new basket", payment.order_ref)
        freed += 1
    return freed
