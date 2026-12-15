"""Canonical dispatch and delivery evidence for physical checkout goods
(Returns CTO Addendum v1.1, Q2 and Q3).

Shipment ── ShipmentItem (OrderItem + quantity [+ device serial])
         └─ DeliveryEvidence (append-only)

* One order may have several parcels and partial deliveries.
* Evidence records who checked what, when, and the evidence reference.
  Courier proof of delivery, or a named staff check of courier evidence, makes
  it "courier-confirmed" — never "indisputably received". A raw staff-entered
  date is "unverified".
* Backdated entries, overrides and disputed evidence adverse to the customer
  need a second, different reviewer before they count (Q3).
* CT-004/005 (apps.sim_change) case shipments are untouched; this is the
  shared service future adapters may reuse. No customer-facing shipment ledger
  is built here (the Delivery Information page presents it later).

All writes go through apps/shipments/services.py.
"""

from django.conf import settings
from django.db import models


class Shipment(models.Model):
    class Status(models.TextChoices):
        CREATED = "created", "Created"
        DISPATCHED = "dispatched", "Dispatched"
        IN_TRANSIT = "in_transit", "In transit"
        DELIVERED = "delivered", "Delivered (courier evidence)"
        DELIVERY_FAILED = "delivery_failed", "Delivery failed"
        RETURNED_TO_SENDER = "returned_to_sender", "Returned to sender"
        DISPUTED = "disputed", "Disputed by customer"

    payment = models.ForeignKey("orders.CheckoutPayment", on_delete=models.PROTECT, related_name="shipments")
    carrier = models.CharField(max_length=60, blank=True, default="")
    tracking_reference = models.CharField(max_length=120, blank=True, default="")
    service = models.CharField(max_length=80, blank=True, default="")
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.CREATED, db_index=True)
    dispatched_at = models.DateTimeField(null=True, blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["carrier", "tracking_reference"], condition=~models.Q(tracking_reference=""),
                name="shipments_unique_tracking_per_carrier",
            ),
        ]
        permissions = [
            ("record_delivery_evidence", "Fulfilment: record shipments and delivery evidence"),
            ("second_review_delivery_evidence",
             "Fulfilment: second review of backdated, override or disputed delivery evidence"),
        ]

    def __str__(self):
        return f"{self.payment.order_ref} · {self.carrier} {self.tracking_reference}".strip()


class ShipmentItem(models.Model):
    shipment = models.ForeignKey(Shipment, on_delete=models.PROTECT, related_name="items")
    order_item = models.ForeignKey("orders.OrderItem", on_delete=models.PROTECT, related_name="shipment_items")
    quantity = models.PositiveIntegerField()
    # Serialised devices only (Q1: separate unit identities only where serialised).
    serial_number = models.CharField(max_length=64, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=models.Q(quantity__gt=0), name="shipments_item_quantity_positive"),
            models.UniqueConstraint(
                fields=["order_item", "serial_number"], condition=~models.Q(serial_number=""),
                name="shipments_unique_serial_per_item",
            ),
        ]


class DeliveryEvidence(models.Model):
    """Append-only. Corrections are new rows that `supersede` an older one."""

    class Kind(models.TextChoices):
        DISPATCHED = "dispatched", "Dispatched"
        CARRIER_EVENT = "carrier_event", "Carrier event"
        DELIVERED = "delivered", "Delivered"
        FAILED_ATTEMPT = "failed_attempt", "Failed attempt"
        CUSTOMER_ACK = "customer_ack", "Customer acknowledged receipt"
        CUSTOMER_DISPUTE = "customer_dispute", "Customer disputes delivery"
        DISPUTE_RESOLVED = "dispute_resolved", "Dispute resolved by staff"
        OVERRIDE = "override", "Staff override"

    class Source(models.TextChoices):
        COURIER_POD = "courier_pod", "Courier proof of delivery"
        COURIER_TRACKING_CHECK = "courier_tracking_check", "Named staff check of courier tracking"
        CARRIER_FEED = "carrier_feed", "Carrier data feed"
        STAFF_ENTRY = "staff_entry", "Staff entry (no courier evidence)"
        CUSTOMER = "customer", "Customer"

    class Confidence(models.TextChoices):
        COURIER_CONFIRMED = "courier_confirmed", "Courier-confirmed"
        UNVERIFIED = "unverified", "Unverified"
        DISPUTED = "disputed", "Disputed"

    class SecondReview(models.TextChoices):
        NOT_REQUIRED = "not_required", "Not required"
        PENDING = "pending", "Awaiting second reviewer"
        APPROVED = "approved", "Approved by second reviewer"
        DECLINED = "declined", "Declined by second reviewer"

    SECOND_REVIEW_FIELDS = frozenset({"second_review", "second_reviewed_by", "second_reviewed_at",
                                      "second_review_note"})

    shipment = models.ForeignKey(Shipment, on_delete=models.PROTECT, related_name="evidence")
    kind = models.CharField(max_length=20, choices=Kind.choices)
    source = models.CharField(max_length=24, choices=Source.choices)
    confidence = models.CharField(max_length=20, choices=Confidence.choices)
    occurred_at = models.DateTimeField()  # when it happened (per the evidence)
    consignment = models.CharField(max_length=120, blank=True, default="")
    carrier = models.CharField(max_length=60, blank=True, default="")
    evidence_uri = models.CharField(max_length=500, blank=True, default="")
    evidence_hash = models.CharField(max_length=128, blank=True, default="")
    safe_place = models.BooleanField(default=False)
    note = models.TextField(blank=True, default="")
    supersedes = models.ForeignKey("self", on_delete=models.PROTECT, null=True, blank=True, related_name="+")

    checked_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True,
                                   related_name="+")
    checked_at = models.DateTimeField(null=True, blank=True)
    recorded_at = models.DateTimeField(auto_now_add=True)

    second_review = models.CharField(max_length=16, choices=SecondReview.choices,
                                     default=SecondReview.NOT_REQUIRED, db_index=True)
    second_review_reason = models.CharField(max_length=200, blank=True, default="")
    second_reviewed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True,
                                           blank=True, related_name="+")
    second_reviewed_at = models.DateTimeField(null=True, blank=True)
    second_review_note = models.TextField(blank=True, default="")

    class Meta:
        ordering = ["shipment_id", "occurred_at", "id"]
        verbose_name_plural = "delivery evidence"

    @property
    def effective(self) -> bool:
        """Counts only if no second review is needed, or it was approved."""
        return self.second_review in (self.SecondReview.NOT_REQUIRED, self.SecondReview.APPROVED)

    def save(self, *args, **kwargs):
        if self.pk is not None:
            fields = set(kwargs.get("update_fields") or ())
            if not fields or not fields <= self.SECOND_REVIEW_FIELDS:
                raise ValueError("Delivery evidence is append-only; record a new entry instead.")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValueError("Delivery evidence is never deleted.")
