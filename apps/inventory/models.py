"""Device stock ledger, reservations and quarantine
(Returns CTO v1.0 §05 and Addendum v1.1 Q4).

StockPosition (one per ProductVariant) holds the current quantities;
StockMovement is the append-only ledger that explains every change;
StockReservation is a checkout hold keyed by (order, origin cart line).

ProductVariant.stock is NOT used: it was never decremented and is not
trusted (Q4). A position becomes usable only after Operations records a
signed opening count and a different Finance person verifies it.

Quantities:
    on_hand      physically sellable units in stock (includes allocated ones)
    allocated    held for unresolved checkouts or sold-but-not-dispatched
    available    on_hand − allocated
    quarantined  returned units awaiting inspection — never sellable
    damaged      written-off / not sellable

All writes go through apps/inventory/services.py, under row locks.
Not wired into checkout until DEVICE_STOCK_RESERVATIONS_ENABLED (B13).
"""

from django.conf import settings
from django.db import models
from django.db.models import F, Q


class StockPosition(models.Model):
    variant = models.OneToOneField("products.ProductVariant", on_delete=models.PROTECT,
                                   related_name="stock_position")
    on_hand = models.IntegerField(default=0)
    allocated = models.IntegerField(default=0)
    quarantined = models.IntegerField(default=0)
    damaged = models.IntegerField(default=0)

    opening_recorded_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True,
                                            blank=True, related_name="+")
    opening_recorded_at = models.DateTimeField(null=True, blank=True)
    opening_source_ref = models.CharField(max_length=200, blank=True, default="")
    opening_verified_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True,
                                            blank=True, related_name="+")
    opening_verified_at = models.DateTimeField(null=True, blank=True)

    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=Q(on_hand__gte=0), name="inventory_on_hand_non_negative"),
            models.CheckConstraint(condition=Q(allocated__gte=0), name="inventory_allocated_non_negative"),
            models.CheckConstraint(condition=Q(allocated__lte=F("on_hand")), name="inventory_never_oversold"),
            models.CheckConstraint(condition=Q(quarantined__gte=0), name="inventory_quarantine_non_negative"),
            models.CheckConstraint(condition=Q(damaged__gte=0), name="inventory_damaged_non_negative"),
        ]
        permissions = [
            ("record_stock_opening", "Operations: record a signed opening stock count"),
            ("verify_stock_opening", "Finance: verify an opening stock count (different person)"),
            ("disposition_quarantine", "Operations: release quarantined units to stock or damaged"),
        ]

    @property
    def available(self) -> int:
        return self.on_hand - self.allocated

    @property
    def verified(self) -> bool:
        return self.opening_verified_at is not None

    def __str__(self):
        return f"{self.variant} · on hand {self.on_hand}, allocated {self.allocated}"


class StockReservation(models.Model):
    class Status(models.TextChoices):
        HELD = "held", "Held (unresolved checkout)"
        COMMITTED = "committed", "Committed (sold)"
        RELEASED = "released", "Released"
        STUCK = "stuck", "Stuck — needs review (payment state uncertain)"

    payment = models.ForeignKey("orders.CheckoutPayment", on_delete=models.PROTECT,
                                related_name="stock_reservations")
    origin_line_id = models.CharField(max_length=160)
    position = models.ForeignKey(StockPosition, on_delete=models.PROTECT, related_name="reservations")
    quantity = models.PositiveIntegerField()
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.HELD, db_index=True)
    expires_at = models.DateTimeField(db_index=True)
    order_item = models.ForeignKey("orders.OrderItem", on_delete=models.PROTECT, null=True, blank=True,
                                   related_name="stock_reservations")
    resolution_note = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    resolved_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            # Q4: "a unique order-item reservation key".
            models.UniqueConstraint(fields=["payment", "origin_line_id"], name="inventory_one_hold_per_line"),
            models.CheckConstraint(condition=Q(quantity__gt=0), name="inventory_hold_quantity_positive"),
        ]


class StockMovement(models.Model):
    """Append-only. Each row says exactly how the position's numbers moved."""

    class Kind(models.TextChoices):
        OPENING = "opening", "Opening count"
        RESERVE = "reserve", "Reserved for checkout"
        RELEASE = "release", "Hold released"
        COMMIT_SALE = "commit_sale", "Sale committed (leaves sellable stock)"
        CANCEL_SALE = "cancel_sale", "Sale cancelled before dispatch (compensation)"
        RETURN_TO_QUARANTINE = "return_quarantine", "Returned unit received into quarantine"
        QUARANTINE_TO_STOCK = "quarantine_to_stock", "Quarantine cleared to sellable stock"
        QUARANTINE_TO_DAMAGED = "quarantine_to_damaged", "Quarantine written off as damaged"

    position = models.ForeignKey(StockPosition, on_delete=models.PROTECT, related_name="movements")
    kind = models.CharField(max_length=24, choices=Kind.choices)
    quantity = models.PositiveIntegerField()
    on_hand_delta = models.IntegerField(default=0)
    allocated_delta = models.IntegerField(default=0)
    quarantined_delta = models.IntegerField(default=0)
    damaged_delta = models.IntegerField(default=0)
    # Makes every movement safe to retry: the same key never moves stock twice.
    idempotency_key = models.CharField(max_length=200, unique=True)
    reservation = models.ForeignKey(StockReservation, on_delete=models.PROTECT, null=True, blank=True,
                                    related_name="movements")
    reference = models.CharField(max_length=80, blank=True, default="")  # CHK- / RET- reference
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True,
                              related_name="+")
    reason = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-id"]

    def save(self, *args, **kwargs):
        if self.pk is not None:
            raise ValueError("Stock movements are append-only.")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValueError("Stock movements are never deleted.")
