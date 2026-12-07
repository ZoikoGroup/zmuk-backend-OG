"""Website checkout → Line (Change plan CTO Addendum V1.1 §01, gates 01–03).

After a paid website checkout's SIMs are activated (`sim_fulfilment`), each
activated SIM becomes one `Line` on the buyer's account, so the customer can
see and manage it like an Add a New Number line.

Rules:

* Owner = the account that was logged in when the checkout was created
  (`CheckoutPayment.user`, set by the server). Never email, order reference,
  MSISDN, or the `user_id` text on the SIM order. Guest checkouts get no Line:
  they stay unclaimed until the existing verified-claim process.
* Only SIMs this order activated (`Sim.order_reference` + ACTIVATED). The
  Line starts PENDING_ACTIVATION and becomes ACTIVE only when a fresh
  Transatel subscriber read says the subscriber is live (gate 02).
* Exactly one Line per checkout subscription (gate 01): row locks, the
  unique (SIM, order reference) constraint and the one-live-line-per-SIM
  rule. A SIM already on a live line of the same account is left as it is;
  on another account it is a conflict: recorded and alerted, never moved
  (gate 03).
* Plan and term come from the server-priced cart line; anything unclear is
  left empty, never filled with catalogue defaults.
* Creating a Line never calls Transatel to change anything, never charges,
  never activates. The only supplier call is a read.
* Behind MAIN_CHECKOUT_LINE_SYNC_ENABLED (off) and only for payments made at
  or after MAIN_CHECKOUT_LINE_SYNC_SINCE; MAIN_CHECKOUT_LINE_SYNC_USER_IDS can
  limit it to canary accounts. Historical orders are never linked here.

`manage.py sync_checkout_lines` repairs missed syncs and re-reads pending lines.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime

from apps.add_line.models import Line, LineEvent
from apps.add_line.services import audit, capacity
from apps.plans.models import Plan
from apps.sims.credentials import mask_identifier
from apps.sims.models import Order as SimOrder
from apps.sims.models import Sim

from .models import CheckoutPayment
from .sim_fulfilment import sim_plan_lines

logger = logging.getLogger("apps.orders")

_LIVE_STATUSES = {"active", "activated"}
SYNC_STATUSES = (CheckoutPayment.SIM_DONE, CheckoutPayment.SIM_REVIEW, CheckoutPayment.SIM_MANUAL)


@dataclass
class SyncResult:
    order_ref: str
    skipped: str = ""                          # why nothing was done, if so
    created: list = field(default_factory=list)
    already_linked: int = 0
    conflicts: list = field(default_factory=list)


# ── Switches ─────────────────────────────────────────────────────────────


def _since():
    raw = (getattr(settings, "MAIN_CHECKOUT_LINE_SYNC_SINCE", "") or "").strip()
    if not raw:
        return None
    value = parse_datetime(raw)
    if value is None and parse_date(raw):
        value = datetime.combine(parse_date(raw), datetime.min.time())
    if value is not None and timezone.is_naive(value):
        value = timezone.make_aware(value)
    return value


def _canary_ids() -> set[str]:
    raw = getattr(settings, "MAIN_CHECKOUT_LINE_SYNC_USER_IDS", "") or ""
    return {part.strip() for part in raw.split(",") if part.strip()}


def why_not(payment: CheckoutPayment) -> str:
    """Why this payment must not be synced, or "" if it may."""
    if not getattr(settings, "MAIN_CHECKOUT_LINE_SYNC_ENABLED", False):
        return "sync switched off"
    since = _since()
    if since is None:
        return "MAIN_CHECKOUT_LINE_SYNC_SINCE not set"
    if payment.created_at < since:
        return "historical order (before MAIN_CHECKOUT_LINE_SYNC_SINCE)"
    if payment.status != CheckoutPayment.STATUS_PAID:
        return "not paid"
    if payment.user_id is None:
        return "guest checkout"
    canary = _canary_ids()
    if canary and str(payment.user_id) not in canary:
        return "not in the canary account list"
    if payment.sim_status not in SYNC_STATUSES:
        return "SIMs not activated yet"
    return ""


# ── Mapping a SIM to its cart line ───────────────────────────────────────


def _cart_line(payment: CheckoutPayment, entry: dict) -> dict | None:
    """The server-priced cart line a SIM was bought on, or None if unclear."""
    lines = sim_plan_lines(payment.payload)
    key = str(entry.get("cart_key") or "")
    prefix = f"{payment.order_ref}-"
    if key.startswith(prefix) and key[len(prefix):].isdigit():
        index = int(key[len(prefix):])
        return lines[index - 1] if 0 < index <= len(lines) else None
    # Older orders without cart_key: only when one cart line has that package.
    matches = [line for line in lines if str(line.get("transatelID") or "") == str(entry.get("transatelID") or "")]
    return matches[0] if len(matches) == 1 else None


def _plan(cart_line: dict | None) -> Plan | None:
    if not cart_line or not cart_line.get("plan_id"):
        return None
    return Plan.objects.filter(pk=cart_line["plan_id"]).first()


# ── Sync ─────────────────────────────────────────────────────────────────


def _conflict(payment, sim, reason: str, result: SyncResult):
    """Record a conflict once (event + team alert); never move the SIM."""
    detail = {"order_ref": payment.order_ref, "sim_id": sim.pk, "reason": reason}
    result.conflicts.append(detail)
    if LineEvent.objects.filter(kind="checkout_line_conflict", detail__order_ref=payment.order_ref,
                                detail__sim_id=sim.pk).exists():
        return
    audit.record("checkout_line_conflict", **detail)
    logger.error("Checkout line conflict for %s (SIM %s): %s", payment.order_ref, mask_identifier(sim.iccid), reason)
    from core.notify import notify_team_of_line_conflict

    transaction.on_commit(lambda: notify_team_of_line_conflict(payment.order_ref, reason))


def sync_payment(payment: CheckoutPayment) -> SyncResult:
    """Create the Lines for one paid checkout. Idempotent; never raises on data problems."""
    result = SyncResult(order_ref=payment.order_ref)
    reason = why_not(payment)
    if reason:
        result.skipped = reason
        return result

    # The SIM order must belong to the same account (a mismatch means the
    # order rows don't agree: don't guess).
    sim_order = SimOrder.objects.filter(order_reference=payment.order_ref).first()
    if sim_order is None:
        result.skipped = "no SIM order"
        return result
    if sim_order.user_id and sim_order.user_id != str(payment.user_id):
        for sim in Sim.objects.filter(order_reference=payment.order_ref):
            _conflict(payment, sim, "SIM order belongs to a different account than the payment", result)
        return result

    entries = {str(e.get("iccid")): e for e in (sim_order.assigned or []) if isinstance(e, dict)}
    sims = Sim.objects.filter(order_reference=payment.order_ref, inventory=Sim.Inventory.ACTIVATED).order_by("pk")
    for sim in sims:
        _sync_sim(payment, sim, entries.get(sim.iccid) or {}, result)
    return result


def _sync_sim(payment, sim, entry, result: SyncResult):
    with transaction.atomic():
        sim = Sim.objects.select_for_update().get(pk=sim.pk)  # serialises webhook / confirm / job
        if Line.objects.filter(sim=sim, source=Line.Source.MAIN_CHECKOUT,
                               source_reference=payment.order_ref).exists():
            result.already_linked += 1
            return
        live = Line.objects.filter(sim=sim, status__in=Line.CAPACITY_STATUSES).first()
        if live is not None:
            if live.owner_id == payment.user_id:
                result.already_linked += 1  # Add a New Number / claim already owns it
            else:
                _conflict(payment, sim, "SIM is already on another account's line", result)
            return

        cart_line = _cart_line(payment, entry)
        plan = _plan(cart_line)
        from apps.line_ledger import services as ledger

        try:
            with transaction.atomic():
                line = Line.objects.create(
                    owner_id=payment.user_id, sim=sim, plan=plan,
                    term=ledger.term_for_duration((cart_line or {}).get("duration")) if plan else "",
                    status=Line.Status.PENDING_ACTIVATION, source=Line.Source.MAIN_CHECKOUT,
                    source_reference=payment.order_ref, current_msisdn=sim.msisdn or "",
                )
                # The new line now occupies the slot this checkout reserved.
                capacity.consume_checkout_hold(payment.order_ref, line)
        except IntegrityError:
            result.already_linked += 1
            return
        audit.record("line_created", line=line, after=line.status, source="main_checkout",
                     order_ref=payment.order_ref)
        if cart_line and plan:
            ledger.seed_from_main_checkout(
                line, order_reference=payment.order_ref, cart_line=cart_line,
                coupon_discount=((payment.payload or {}).get("totals") or {}).get("discount"),
            )
        result.created.append(line)


def confirm_activation(line: Line, service=None) -> bool:
    """Read the subscriber back from Transatel; ACTIVE only if it is live (gate 02).

    Read-only: nothing is changed at the supplier. Returns True if the line is
    now ACTIVE. Any supplier problem leaves it pending for the next run.
    """
    if line.status != Line.Status.PENDING_ACTIVATION or line.sim_id is None:
        return line.status == Line.Status.ACTIVE
    from apps.sims.transatel import TransatelError, get_service

    try:
        service = service or get_service()
        subscriber = service.get_subscriber_by_serial(line.sim.serial_number or line.sim.iccid) or {}
    except TransatelError as exc:
        logger.warning("Subscriber read failed for checkout line %s: %s", line.uuid, exc)
        return False
    if str(subscriber.get("status", "") or "").strip().lower() not in _LIVE_STATUSES:
        return False
    with transaction.atomic():
        locked = Line.objects.select_for_update().get(pk=line.pk)
        if locked.status != Line.Status.PENDING_ACTIVATION:
            return locked.status == Line.Status.ACTIVE
        locked.status = Line.Status.ACTIVE
        locked.activated_at = timezone.now()
        locked.current_msisdn = locked.current_msisdn or str(subscriber.get("msisdn") or "") or locked.sim.msisdn
        locked.save(update_fields=["status", "activated_at", "current_msisdn", "updated_at"])
        audit.record("line_activated", line=locked, before=Line.Status.PENDING_ACTIVATION, after=locked.status,
                     source="subscriber_read")
        from apps.add_line import signals

        signals.send(signals.line_activated, sender=CheckoutPayment, line=locked)
    line.refresh_from_db()
    return True


def after_fulfilment(payment_pk: int) -> None:
    """Hook called by sim_fulfilment once a payment's SIMs were processed.

    Never raises: a problem here must not affect the order, payment or SIMs.
    """
    try:
        payment = CheckoutPayment.objects.get(pk=payment_pk)
        result = sync_payment(payment)
        for line in result.created:
            confirm_activation(line)
    except Exception:
        logger.exception("Checkout line sync failed for payment %s (the sync job will retry)", payment_pk)


# ── Scheduled repair (manage.py sync_checkout_lines) ─────────────────────


def payments_to_repair():
    """Paid, logged-in payments since the sync start whose SIMs were processed.

    Includes payments that already have some Lines: a SIM activated later (for
    example by hand after a review) still gets its Line. `sync_payment` is
    idempotent, so re-running costs only a few reads.
    """
    since = _since()
    if not getattr(settings, "MAIN_CHECKOUT_LINE_SYNC_ENABLED", False) or since is None:
        return CheckoutPayment.objects.none()
    return (CheckoutPayment.objects.filter(status=CheckoutPayment.STATUS_PAID, user__isnull=False,
                                           sim_status__in=SYNC_STATUSES, created_at__gte=since)
            .order_by("created_at"))


def pending_lines():
    return Line.objects.filter(source=Line.Source.MAIN_CHECKOUT, status=Line.Status.PENDING_ACTIVATION) \
        .select_related("sim")


OVERDUE_KIND = "checkout_line_activation_overdue"


def _flag_overdue(line: Line, stats) -> None:
    """Record once that a checkout line has waited too long for activation.

    It stays PENDING_ACTIVATION (a paid order is not proof of an active line,
    V1.2 §03) and appears in Line events for Operations; never marked active
    or cancelled automatically.
    """
    if LineEvent.objects.filter(line=line, kind=OVERDUE_KIND).exists():
        return
    audit.record(OVERDUE_KIND, line=line, after=line.status, order_ref=line.source_reference)
    logger.warning("Checkout line %s still not active after %sh", line.uuid,
                   settings.MAIN_CHECKOUT_LINE_SYNC_OVERDUE_HOURS)
    stats.add("overdue_flagged")


def run_repair(service=None):
    """One run of `manage.py sync_checkout_lines` (V1.2 §05, QA-13).

    * Each payment and line is handled on its own: one failure never stops
      the rest and is retried on the next run (all steps are idempotent).
    * At most MAIN_CHECKOUT_LINE_SYNC_READ_LIMIT supplier reads per run.
    * Lines still pending after MAIN_CHECKOUT_LINE_SYNC_OVERDUE_HOURS are
      flagged once for Operations instead of being retried silently forever.
    Returns the JobStats (counts are also logged as one summary line).
    """
    from core.jobs import JobStats

    stats = JobStats("sync_checkout_lines")
    for payment in payments_to_repair():
        try:
            result = sync_payment(payment)
        except Exception as exc:
            stats.failed(payment.order_ref, exc)
            continue
        stats.add("payments_checked")
        stats.add("lines_created", len(result.created))
        stats.add("conflicts", len(result.conflicts))

    read_limit = settings.MAIN_CHECKOUT_LINE_SYNC_READ_LIMIT
    overdue_before = timezone.now() - timedelta(hours=settings.MAIN_CHECKOUT_LINE_SYNC_OVERDUE_HOURS)
    # Least recently checked first; each checked line moves to the back of the
    # queue, so a backlog larger than the read limit is still worked through.
    for line in pending_lines().order_by("updated_at")[:read_limit]:
        try:
            if confirm_activation(line, service=service):
                stats.add("lines_activated")
            else:
                Line.objects.filter(pk=line.pk, status=Line.Status.PENDING_ACTIVATION) \
                    .update(updated_at=timezone.now())
                if line.created_at <= overdue_before:
                    _flag_overdue(line, stats)
        except Exception as exc:
            stats.failed(str(line.uuid), exc)
        stats.add("supplier_reads")
    stats.log()
    return stats
