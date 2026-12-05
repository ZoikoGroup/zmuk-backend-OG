"""Activate the SIMs a paid website checkout bought — on the server.

Incident 1 Dec 2026: since 6 Oct the checkout page stopped asking the backend
to place the SIM order after payment, and nothing on the server did it either,
so customers paid but were never activated on Transatel.

Now, once a checkout is paid and processed (`views._process_checkout_payment`,
reached from the Stripe webhook or the page's confirm call), its SIM plan lines
are activated here with the same code the old endpoint used
(`apps.sims.fulfilment.place_sim_order`). The customer's browser is no longer
involved.

Progress is kept on the payment (`CheckoutPayment.sim_status`):

    pending ──► processing ──► done
       │            │
       │            ├──► failed         nothing was activated: retried by
       │            │                   `manage.py reconcile_sim_orders`, up to
       │            │                   MAX_ATTEMPTS, then left for the team
       │            └──► needs_review   unclear or partial result: a person
       │                                must check Transatel (never retried)
       └──► held   the purchase supplier-write switch is off: nothing is sent;
                   continues by itself once the switch is turned on

Rules that keep this safe:
* (U4/G1) Right before activating, the payment is checked again with Stripe
  (`payment_verification.verify`). A payment that no longer checks out —
  refunded, disputed, wrong amount, not this order's — goes to needs_review
  and nothing is activated. So editing an order's status by hand can never
  activate an unpaid order.
* (U4/G4) Nothing is sent while the purchase supplier-write switch is off.
* Only payments marked `pending` by this code are ever touched. Payments made
  before it existed stay blank and are never activated automatically.
* A row lock on the payment means the webhook, the confirm call and the
  reconcile job can never run the same order at the same time.
* A payment that already has an activated SIM is never activated again.
* The team is emailed whenever an order fails or needs review.
"""

from __future__ import annotations

import logging
import threading
from datetime import timedelta

from django.conf import settings
from django.db import connection, transaction
from django.utils import timezone

from core.notify import notify_team_of_sim_problem

from .models import CheckoutPayment

logger = logging.getLogger("apps.orders")

MAX_ATTEMPTS = 3
PENDING_GRACE = timedelta(minutes=2)       # let the inline run start first
RETRY_AFTER = timedelta(minutes=5)         # gap between automatic retries
STALE_PROCESSING = timedelta(minutes=15)   # a run that never finished


# ── Which cart lines need a SIM ──────────────────────────────────────────

def sim_type_of(item: dict) -> str:
    """'esim' / 'psim' for a cart line, or '' when it isn't a SIM."""
    raw_meta = ((item.get("_raw") or {}).get("metadata") or {}) if isinstance(item.get("_raw"), dict) else {}
    value = (
        item.get("simTypeKey")
        or item.get("simType")
        or (item.get("metadata") or {}).get("simType")
        or raw_meta.get("simType")
        or ""
    )
    value = str(value).lower()
    if "esim" in value:
        return "esim"
    if "psim" in value:
        return "psim"
    return ""


def sim_plan_lines(payload) -> list[dict]:
    """Cart lines that need a SIM activated: SIM plans, never products."""
    lines = []
    for item in (payload or {}).get("cart") or []:
        if not isinstance(item, dict):
            continue
        raw_type = (item.get("_raw") or {}).get("type") if isinstance(item.get("_raw"), dict) else None
        if (item.get("type") or raw_type) == "product":
            continue
        if sim_type_of(item):
            lines.append(item)
    return lines


def build_sim_order(payment: CheckoutPayment):
    """The validated SIM order for a payment, or (None, [problems])."""
    from apps.sims.serializers import SimOrderSerializer

    payload = payment.payload or {}
    billing = {k: v for k, v in (payload.get("billingAddress") or {}).items() if isinstance(v, str)}

    items, problems = [], []
    for index, line in enumerate(sim_plan_lines(payload), start=1):
        name = str(line.get("title") or line.get("name") or "")
        code = str(line.get("transatelID") or "").strip()
        if not code:
            problems.append(f"'{name}' has no Transatel plan code (transatelID).")
            continue
        try:
            quantity = max(1, int(line.get("quantity") or 1))
        except (TypeError, ValueError):
            quantity = 1
        items.append({
            "cartKey": f"{payment.order_ref}-{index}",
            "name": name,
            "simType": sim_type_of(line),
            "transatelID": code,
            "quantity": quantity,
        })
    if problems:
        return None, problems
    if not items:
        return None, ["The order has no SIM plan lines."]

    body = {
        "order_reference": payment.order_ref,
        "email": payment.email or billing.get("email", ""),
        "user_id": str(payment.user_id or ""),
        "country_code": "UK",
        "billing": billing,
        "items": items,
    }
    serializer = SimOrderSerializer(data=body)
    if not serializer.is_valid() and "billing" in serializer.errors:
        # A bad billing field (e.g. a malformed email) must not block the SIM:
        # drop the billing block's email and keep the rest.
        body["billing"] = {k: v for k, v in billing.items() if k != "email"}
        serializer = SimOrderSerializer(data=body)
    if not serializer.is_valid():
        return None, [f"Order details are not valid: {serializer.errors}"]
    return serializer.validated_data, []


# ── Running it ───────────────────────────────────────────────────────────

def dispatch(payment_pk: int) -> None:
    """Start fulfilment once the current transaction commits.

    SIM_FULFILMENT_MODE:
      "thread" (default) — in a background thread, so the Stripe webhook and
                           the page's confirm call answer straight away;
      "inline"           — in the calling request (used by tests);
      "off"              — do nothing (the reconcile job still picks it up).
    """
    mode = getattr(settings, "SIM_FULFILMENT_MODE", "thread")
    if mode == "off":
        return
    if mode == "inline":
        transaction.on_commit(lambda: fulfil_payment(payment_pk))
        return

    def run():
        try:
            fulfil_payment(payment_pk)
        except Exception:
            logger.exception("SIM fulfilment thread crashed for payment %s", payment_pk)
        finally:
            connection.close()

    # Not a daemon thread: a graceful server restart waits for it to finish.
    transaction.on_commit(
        lambda: threading.Thread(target=run, name=f"sim-fulfilment-{payment_pk}").start()
    )


def _is_due(payment: CheckoutPayment | None) -> bool:
    """Paid, and waiting for (another) activation attempt."""
    if payment is None or payment.status != CheckoutPayment.STATUS_PAID:
        return False
    if payment.sim_status in (CheckoutPayment.SIM_PENDING, CheckoutPayment.SIM_HELD):
        return True
    return payment.sim_status == CheckoutPayment.SIM_FAILED and payment.sim_attempts < MAX_ATTEMPTS


def _hold(payment: CheckoutPayment) -> None:
    """Supplier writes are off: park the order, sending nothing."""
    CheckoutPayment.objects.filter(
        pk=payment.pk, sim_status__in=[CheckoutPayment.SIM_PENDING, CheckoutPayment.SIM_HELD],
    ).update(sim_status=CheckoutPayment.SIM_HELD, updated_at=timezone.now())
    logger.info("SIM activation for %s held: purchase supplier writes are switched off", payment.order_ref)


def _payment_refused(payment: CheckoutPayment, verdict) -> None:
    """The payment no longer checks out with Stripe: a person must look."""
    from .payment_verification import record_refusal

    record_refusal(payment, verdict, "fulfilment")
    payment.refresh_from_db()
    payment.sim_status = CheckoutPayment.SIM_REVIEW
    payment.sim_last_error = f"Payment check failed, nothing was activated. {verdict}"[:2000]
    payment.save(update_fields=["sim_status", "sim_last_error", "updated_at"])
    _alert(payment)


def _claim(payment_pk: int):
    """Lock the payment and mark it processing. Returns it, or None to skip."""
    from apps.sims.models import Sim

    from . import line_cap

    already_activated = None
    limit_hold = ""
    with transaction.atomic():
        payment = CheckoutPayment.objects.select_for_update().filter(pk=payment_pk).first()
        if not _is_due(payment):
            return None

        if Sim.objects.filter(order_reference=payment.order_ref, inventory=Sim.Inventory.ACTIVATED).exists():
            payment.sim_status = CheckoutPayment.SIM_REVIEW
            payment.sim_last_error = "A SIM is already activated for this order, so no other SIM was activated."
            payment.save(update_fields=["sim_status", "sim_last_error", "updated_at"])
            already_activated = payment
        elif limit_hold := line_cap.commit_slots(payment):
            # Five-line limit: paid, but no confirmed slot → nothing goes to
            # Transatel; Operations resolve it (exception or refund).
            payment.sim_status = CheckoutPayment.SIM_REVIEW
            payment.sim_last_error = limit_hold
            payment.save(update_fields=["sim_status", "sim_last_error", "updated_at"])
        else:
            payment.sim_status = CheckoutPayment.SIM_PROCESSING
            payment.sim_attempts += 1
            payment.sim_attempted_at = timezone.now()
            payment.save(update_fields=["sim_status", "sim_attempts", "sim_attempted_at", "updated_at"])

    if already_activated is not None:
        _alert(already_activated)  # outside the lock: sending email can be slow
        return None
    if limit_hold:
        line_cap.hold_for_operations(payment, limit_hold)
        return None
    return payment


def _activate(payment: CheckoutPayment):
    """Place the SIM order. Returns (sim_status, detail)."""
    from apps.sims.fulfilment import place_sim_order

    data, problems = build_sim_order(payment)
    if problems:
        return CheckoutPayment.SIM_REVIEW, " ".join(problems)

    requested = sum(item["quantity"] for item in data["items"])
    result = place_sim_order(data, payload={"source": "checkout", **dict(data)})
    detail = "; ".join(str(e) for e in result.errors)

    if result.blocked:  # switched off between the check and the order
        return CheckoutPayment.SIM_HELD, result.blocked
    if result.not_configured:
        return CheckoutPayment.SIM_FAILED, result.not_configured
    if result.uncertain:
        return CheckoutPayment.SIM_REVIEW, (
            "Transatel gave no clear answer for SIM(s) "
            + ", ".join(result.uncertain)
            + ", which may have been activated anyway (they were put back in stock). "
            + detail
        )
    if len(result.assigned) >= requested:
        return CheckoutPayment.SIM_DONE, detail
    if not result.assigned:
        return CheckoutPayment.SIM_FAILED, detail or "No SIMs could be assigned."
    return CheckoutPayment.SIM_REVIEW, f"Only {len(result.assigned)} of {requested} SIMs were activated. {detail}"


def fulfil_payment(payment_pk: int) -> str:
    """Activate the SIMs for one paid checkout. Safe to call more than once.

    Returns the resulting sim_status, "skipped" if there was nothing to do,
    or "deferred" if Stripe could not be asked (tried again later).
    """
    from apps.sims import supplier_switch

    from . import payment_verification

    payment = CheckoutPayment.objects.filter(pk=payment_pk).first()
    if not _is_due(payment):
        return "skipped"

    if not supplier_switch.writes_allowed(supplier_switch.PURCHASE):
        _hold(payment)
        return CheckoutPayment.SIM_HELD

    try:
        verdict = payment_verification.verify(payment)
    except payment_verification.StripeUnavailable as exc:
        logger.warning("SIM fulfilment for %s deferred: Stripe unavailable (%s)", payment.order_ref, exc)
        return "deferred"
    if not verdict.ok:
        _payment_refused(payment, verdict)
        return CheckoutPayment.SIM_REVIEW

    payment = _claim(payment_pk)
    if payment is None:
        return "skipped"

    try:
        outcome, detail = _activate(payment)
    except Exception as exc:
        # Something broke part-way: SIMs may be reserved or even activated.
        logger.exception("SIM fulfilment failed unexpectedly for %s", payment.order_ref)
        outcome, detail = CheckoutPayment.SIM_REVIEW, f"Unexpected error: {type(exc).__name__}: {exc}"

    payment.sim_status = outcome
    payment.sim_last_error = (detail or "")[:2000]
    update_fields = ["sim_status", "sim_last_error", "updated_at"]
    if outcome == CheckoutPayment.SIM_HELD:
        # Nothing was sent, so this was not a real attempt.
        payment.sim_attempts = max(0, payment.sim_attempts - 1)
        update_fields.append("sim_attempts")
    payment.save(update_fields=update_fields)

    if outcome == CheckoutPayment.SIM_HELD:
        return outcome
    if outcome == CheckoutPayment.SIM_DONE:
        _mark_cart_orders_completed(payment)
        logger.info("SIMs activated for %s", payment.order_ref)
    else:
        logger.warning("SIM fulfilment for %s ended as %s: %s", payment.order_ref, outcome, detail)
        _alert(payment)

    # Activated SIMs → Lines on the buyer's account (off unless
    # MAIN_CHECKOUT_LINE_SYNC_ENABLED; never raises, never changes the order).
    from .line_sync import after_fulfilment

    after_fulfilment(payment.pk)
    return outcome


def _mark_cart_orders_completed(payment: CheckoutPayment) -> None:
    from apps.sim_orders.models import SimCartOrder

    try:
        SimCartOrder.objects.filter(
            raw_data__checkout_order_ref=payment.order_ref,
            status=SimCartOrder.STATUS_RECEIVED,
        ).update(status=SimCartOrder.STATUS_COMPLETED)
    except Exception:
        logger.exception("Could not mark SIM cart orders completed for %s", payment.order_ref)


def _alert(payment: CheckoutPayment) -> None:
    status = payment.sim_status
    if status == CheckoutPayment.SIM_FAILED and payment.sim_attempts < MAX_ATTEMPTS:
        label = f"Failed (attempt {payment.sim_attempts} of {MAX_ATTEMPTS})"
        next_step = (
            "Nothing was activated. The server will try again automatically in a few minutes "
            "(reconcile_sim_orders job). Act only if the cause needs fixing, e.g. no SIMs in stock."
        )
    elif status == CheckoutPayment.SIM_FAILED:
        label = f"Failed after {payment.sim_attempts} attempts"
        next_step = (
            "Nothing was activated and there are no more automatic retries. Fix the cause, then set "
            "'Sim status' to Pending in admin to try again, or activate by hand and set it to Handled manually."
        )
    else:
        label = "Needs review"
        next_step = (
            "Check on Transatel whether a SIM was activated for this order before doing anything. Then either "
            "activate by hand and set 'Sim status' to Handled manually, or set it to Pending to let the server try again."
        )
    notify_team_of_sim_problem(payment.order_ref, payment.email, label, payment.sim_last_error, next_step)


# ── Scheduled clean-up (manage.py reconcile_sim_orders) ──────────────────

def held_payments():
    return CheckoutPayment.objects.filter(
        status=CheckoutPayment.STATUS_PAID, sim_status=CheckoutPayment.SIM_HELD,
    )


def release_held() -> int:
    """Start every held order (called when the purchase switch is turned on).
    Each one is still checked again with Stripe before anything is sent."""
    count = 0
    for pk in held_payments().values_list("pk", flat=True):
        dispatch(pk)
        count += 1
    return count


def due_payments(now=None):
    """What the reconcile job should act on: (to_run, stale)."""
    from apps.sims import supplier_switch

    now = now or timezone.now()
    paid = CheckoutPayment.objects.filter(status=CheckoutPayment.STATUS_PAID)
    held = list(held_payments()) if supplier_switch.writes_allowed(supplier_switch.PURCHASE) else []
    to_run = held + list(
        paid.filter(sim_status=CheckoutPayment.SIM_PENDING, updated_at__lte=now - PENDING_GRACE)
    ) + list(
        paid.filter(
            sim_status=CheckoutPayment.SIM_FAILED,
            sim_attempts__lt=MAX_ATTEMPTS,
            sim_attempted_at__lte=now - RETRY_AFTER,
        )
    )
    stale = list(
        paid.filter(sim_status=CheckoutPayment.SIM_PROCESSING, sim_attempted_at__lte=now - STALE_PROCESSING)
    )
    return to_run, stale


def mark_stale(payment: CheckoutPayment) -> bool:
    """A run that never finished (e.g. server restart): hand it to a person."""
    detail = (
        "Activation started but never finished (server restart or timeout). "
        "A SIM may or may not have been activated on Transatel."
    )
    updated = CheckoutPayment.objects.filter(
        pk=payment.pk, sim_status=CheckoutPayment.SIM_PROCESSING
    ).update(sim_status=CheckoutPayment.SIM_REVIEW, sim_last_error=detail, updated_at=timezone.now())
    if updated:
        payment.refresh_from_db()
        _alert(payment)
    return bool(updated)
