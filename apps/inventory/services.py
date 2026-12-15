"""The only way device stock moves (Returns CTO v1.0 §05, Addendum v1.1 Q4).

Every change locks the StockPosition row(s) (in primary-key order, so two
baskets can't deadlock), applies the deltas, and appends a StockMovement with
an idempotency key: retrying the same step never moves stock twice. The
database constraints (allocated ≤ on_hand, nothing negative) are the last
line of defence against overselling.

Movements
    reserve        allocated +q                  (checkout hold, before payment)
    release        allocated −q                  (hold released on a verified safe terminal state)
    commit_sale    on_hand −q, allocated −q      (once, after verified payment + fulfilment authority)
    cancel_sale    on_hand +q                    (compensation: cancelled before dispatch)
    return → quarantine          quarantined +q  (never straight back to sellable stock)
    quarantine → stock / damaged (named Operations action)

Reservation expiry (Q4, used by B13 when wired into checkout): at TTL the
caller first asks Stripe about the order's PaymentIntent; `expiry_action`
says what is safe. Never release while payment is processing, paid, captured
or uncertain.
"""

from __future__ import annotations

import logging
from datetime import timedelta

from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone

from .models import StockMovement, StockPosition, StockReservation

logger = logging.getLogger("apps.inventory")

OPENING_PERM = "inventory.record_stock_opening"
VERIFY_PERM = "inventory.verify_stock_opening"
QUARANTINE_PERM = "inventory.disposition_quarantine"

K = StockMovement.Kind
R = StockReservation.Status


class InventoryRefused(Exception):
    def __init__(self, code: str, message: str, **extra):
        super().__init__(message)
        self.code, self.message, self.extra = code, message, extra


def _staff(user, perm: str) -> bool:
    return bool(user is not None and user.is_authenticated and user.is_active and user.is_staff
                and user.has_perm(perm))


def _require(user, perm: str) -> None:
    if not _staff(user, perm):
        raise InventoryRefused("NOT_AUTHORISED", "You don't have permission for this stock action.")


def _locked_position(variant_id: int, create: bool = False) -> StockPosition:
    if create:
        StockPosition.objects.get_or_create(variant_id=variant_id)
    try:
        return StockPosition.objects.select_for_update().get(variant_id=variant_id)
    except StockPosition.DoesNotExist:
        raise InventoryRefused("NO_POSITION", "This item has no stock position (no opening count yet).")


def _move(position: StockPosition, kind: str, quantity: int, key: str, *, on_hand=0, allocated=0,
          quarantined=0, damaged=0, reservation=None, reference="", actor=None, reason="") -> StockMovement:
    """Apply deltas to a LOCKED position and append the movement. Idempotent by `key`."""
    existing = StockMovement.objects.filter(idempotency_key=key).first()
    if existing is not None:
        return existing
    position.on_hand += on_hand
    position.allocated += allocated
    position.quarantined += quarantined
    position.damaged += damaged
    if min(position.on_hand, position.allocated, position.quarantined, position.damaged) < 0 \
            or position.allocated > position.on_hand:
        raise InventoryRefused("INSUFFICIENT_STOCK", "Not enough stock for this movement.",
                               variant_id=position.variant_id)
    position.save(update_fields=["on_hand", "allocated", "quarantined", "damaged", "updated_at"])
    return StockMovement.objects.create(
        position=position, kind=kind, quantity=quantity, on_hand_delta=on_hand, allocated_delta=allocated,
        quarantined_delta=quarantined, damaged_delta=damaged, idempotency_key=key, reservation=reservation,
        reference=reference[:80], actor=actor if getattr(actor, "is_authenticated", False) else None,
        reason=reason,
    )


# ── opening count (Q4: signed by Operations, verified by a different Finance person) ──


def record_opening(variant, quantity: int, *, actor, source_ref: str) -> StockPosition:
    _require(actor, OPENING_PERM)
    if int(quantity) < 0:
        raise InventoryRefused("BAD_QUANTITY", "An opening count can't be negative.")
    if not (source_ref or "").strip():
        raise InventoryRefused("SOURCE_REQUIRED", "Give the stock count document / source reference.")
    with transaction.atomic():
        position = _locked_position(variant.pk, create=True)
        if position.opening_recorded_at is not None:
            raise InventoryRefused("ALREADY_OPENED", "An opening count was already recorded for this item.")
        position.opening_recorded_by, position.opening_recorded_at = actor, timezone.now()
        position.opening_source_ref = source_ref.strip()[:200]
        position.save(update_fields=["opening_recorded_by", "opening_recorded_at", "opening_source_ref",
                                     "updated_at"])
        _move(position, K.OPENING, int(quantity), f"opening:{variant.pk}", on_hand=int(quantity),
              actor=actor, reason=f"Opening count ({source_ref.strip()[:150]})")
    return position


def verify_opening(variant, *, actor) -> StockPosition:
    _require(actor, VERIFY_PERM)
    with transaction.atomic():
        position = _locked_position(variant.pk)
        if position.opening_recorded_at is None:
            raise InventoryRefused("NO_OPENING", "No opening count to verify.")
        if position.opening_verified_at is not None:
            raise InventoryRefused("ALREADY_VERIFIED", "This opening count is already verified.")
        if position.opening_recorded_by_id == actor.pk:
            raise InventoryRefused("SAME_PERSON", "The opening count must be verified by a different person.")
        position.opening_verified_by, position.opening_verified_at = actor, timezone.now()
        position.save(update_fields=["opening_verified_by", "opening_verified_at", "updated_at"])
    return position


# ── checkout holds ────────────────────────────────────────────────────────


def ttl() -> timedelta:
    return timedelta(minutes=int(getattr(settings, "DEVICE_STOCK_RESERVATION_TTL_MINUTES", 30)))


def reserve(payment, lines) -> list[StockReservation]:
    """Hold stock for a whole basket, or nothing (raises InventoryRefused).

    `lines`: iterable of (origin_line_id, variant_id, quantity). Idempotent:
    a line already held for this payment is not held again.
    """
    lines = [(str(o), int(v), int(q)) for o, v, q in lines]
    if any(q < 1 for _, _, q in lines):
        raise InventoryRefused("BAD_QUANTITY", "Quantities must be at least 1.")
    held = []
    with transaction.atomic():
        positions = {p.variant_id: p for p in StockPosition.objects.select_for_update()
                     .filter(variant_id__in={v for _, v, _ in lines}).order_by("pk")}
        expires = timezone.now() + ttl()
        for origin, variant_id, qty in lines:
            existing = StockReservation.objects.filter(payment=payment, origin_line_id=origin).first()
            if existing is not None:
                held.append(existing)
                continue
            position = positions.get(variant_id)
            if position is None or not position.verified:
                raise InventoryRefused("STOCK_NOT_VERIFIED", "This item has no verified stock count yet.",
                                       variant_id=variant_id)
            if position.available < qty:
                raise InventoryRefused("OUT_OF_STOCK", "Not enough of this item is in stock.",
                                       variant_id=variant_id, available=max(position.available, 0))
            try:
                with transaction.atomic():
                    reservation = StockReservation.objects.create(
                        payment=payment, origin_line_id=origin, position=position, quantity=qty, expires_at=expires)
            except IntegrityError:
                raise InventoryRefused("DUPLICATE_HOLD", "This line is already held.")
            _move(position, K.RESERVE, qty, f"reserve:{payment.pk}:{origin}", allocated=qty,
                  reservation=reservation, reference=payment.order_ref)
            held.append(reservation)
    return held


def _locked_reservation(reservation_id: int):
    reservation = StockReservation.objects.select_for_update().get(pk=reservation_id)
    position = StockPosition.objects.select_for_update().get(pk=reservation.position_id)
    return reservation, position


def commit(reservation: StockReservation, *, order_item=None) -> StockReservation:
    """One sale movement after verified payment and fulfilment authority. Idempotent."""
    with transaction.atomic():
        res, position = _locked_reservation(reservation.pk)
        if res.status == R.COMMITTED:
            return res
        if res.status == R.RELEASED:
            raise InventoryRefused("HOLD_RELEASED",
                                   "The hold was already released; the sale needs manual stock review.")
        _move(position, K.COMMIT_SALE, res.quantity, f"commit:{res.pk}", on_hand=-res.quantity,
              allocated=-res.quantity, reservation=res, reference=res.payment.order_ref)
        res.status, res.resolved_at = R.COMMITTED, timezone.now()
        if order_item is not None:
            res.order_item = order_item
        res.save(update_fields=["status", "resolved_at", "order_item"])
    return res


def release(reservation: StockReservation, *, reason: str) -> StockReservation:
    """Give a hold back. Only for a HELD/STUCK hold whose payment is verified safe."""
    with transaction.atomic():
        res, position = _locked_reservation(reservation.pk)
        if res.status == R.RELEASED:
            return res
        if res.status == R.COMMITTED:
            raise InventoryRefused("ALREADY_SOLD", "This hold became a sale; use cancel_sale instead.")
        _move(position, K.RELEASE, res.quantity, f"release:{res.pk}", allocated=-res.quantity,
              reservation=res, reference=res.payment.order_ref, reason=reason)
        res.status, res.resolved_at, res.resolution_note = R.RELEASED, timezone.now(), reason[:1000]
        res.save(update_fields=["status", "resolved_at", "resolution_note"])
    return res


def mark_stuck(reservation: StockReservation, *, reason: str) -> StockReservation:
    """Payment state uncertain at expiry: keep the stock held and flag it (alert)."""
    with transaction.atomic():
        res = StockReservation.objects.select_for_update().get(pk=reservation.pk)
        if res.status == R.HELD:
            res.status, res.resolution_note = R.STUCK, reason[:1000]
            res.save(update_fields=["status", "resolution_note"])
            logger.warning("Stock hold %s for %s is stuck: %s", res.pk, res.payment.order_ref, reason)
    return res


def cancel_sale(reservation: StockReservation, *, actor, reason: str) -> StockReservation:
    """Compensation for a committed sale cancelled before dispatch (goods never left)."""
    _require(actor, QUARANTINE_PERM)
    with transaction.atomic():
        res, position = _locked_reservation(reservation.pk)
        if res.status != R.COMMITTED:
            raise InventoryRefused("NOT_SOLD", "Only a committed sale can be cancelled.")
        _move(position, K.CANCEL_SALE, res.quantity, f"cancel:{res.pk}", on_hand=res.quantity,
              reservation=res, reference=res.payment.order_ref, actor=actor, reason=reason)
    return res


# Stripe PaymentIntent statuses (Q4).
CANCELLABLE = {"requires_payment_method", "requires_confirmation", "requires_action"}
NEVER_RELEASE = {"processing", "succeeded", "requires_capture"}


def expiry_action(intent_status: str | None) -> str:
    """What to do with an expired hold, given Stripe's current PaymentIntent status.

    "release"            — payment canceled: safe terminal state.
    "cancel_then_release"— not started/abandoned: cancel the PaymentIntent with
                           Stripe first; release only once Stripe confirms canceled.
    "keep"               — processing / paid / captured: never release (the sale commits via the webhook).
    "stuck"              — anything else or unknown: keep holding and alert.
    """
    if intent_status == "canceled":
        return "release"
    if intent_status in CANCELLABLE:
        return "cancel_then_release"
    if intent_status in NEVER_RELEASE:
        return "keep"
    return "stuck"


# ── returns and quarantine (v1.0 §05) ────────────────────────────────────


def receive_return(variant, quantity: int, *, reference: str, key: str, actor) -> StockMovement:
    """A returned unit arrives: quarantine only, never straight back to sellable stock."""
    _require(actor, QUARANTINE_PERM)
    with transaction.atomic():
        position = _locked_position(variant.pk, create=True)
        return _move(position, K.RETURN_TO_QUARANTINE, int(quantity), f"return:{key}",
                     quarantined=int(quantity), reference=reference, actor=actor, reason="Returned unit received")


def disposition_quarantine(variant, quantity: int, *, to: str, actor, reason: str, key: str) -> StockMovement:
    """Named Operations decision after inspection: `to` is "stock" or "damaged"."""
    _require(actor, QUARANTINE_PERM)
    if not (reason or "").strip():
        raise InventoryRefused("REASON_REQUIRED", "Give the inspection outcome.")
    qty = int(quantity)
    with transaction.atomic():
        position = _locked_position(variant.pk)
        if to == "stock":
            return _move(position, K.QUARANTINE_TO_STOCK, qty, f"qstock:{key}", quarantined=-qty, on_hand=qty,
                         actor=actor, reason=reason)
        if to == "damaged":
            return _move(position, K.QUARANTINE_TO_DAMAGED, qty, f"qdamaged:{key}", quarantined=-qty,
                         damaged=qty, actor=actor, reason=reason)
    raise InventoryRefused("BAD_TARGET", "Quarantine can only go to 'stock' or 'damaged'.")
