import uuid

from django.conf import settings
from django.db import models


class BqOrder(models.Model):
    raw_data = models.JSONField()
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"Bq Order #{self.id}"


class CheckoutPayment(models.Model):
    """Tracks a checkout-page PaymentIntent. Created BEFORE payment (holds
    the full cart/billing payload), confirmed by the webhook AFTER Stripe
    confirms payment. This is the source of truth — the browser's word alone
    is never trusted for order creation.
    """

    STATUS_PENDING = "pending"
    STATUS_PAID = "paid"
    STATUS_FAILED = "failed"
    STATUS_CHOICES = [
        (STATUS_PENDING, "Pending"),
        (STATUS_PAID, "Paid"),
        (STATUS_FAILED, "Failed"),
    ]

    order_ref = models.CharField(max_length=24, unique=True, editable=False)
    # Payment-to-order binding (CTO directive v1.3, U4/G1): the PaymentIntent
    # the SERVER created for this order is pinned here when the order is made
    # and can never be replaced. Only `payment_verification` may mark the order
    # paid, after checking this exact intent with Stripe.
    # The logged-in buyer (null for guest checkouts and older payments).
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="checkout_payments",
    )
    stripe_payment_intent_id = models.CharField(max_length=255, blank=True, default="")
    # Set when the customer paid with one of their saved cards (audit only).
    saved_payment_method = models.ForeignKey(
        "payment_methods.PaymentMethod",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    email = models.EmailField(db_index=True, blank=True, default="")
    amount_pence = models.PositiveIntegerField()
    currency = models.CharField(max_length=8, default="gbp")
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default=STATUS_PENDING)
    payload = models.JSONField()  # full { billingAddress, shippingAddress, cart, totals, coupon }
    processed = models.BooleanField(default=False)  # true once order rows are created
    # When Stripe last confirmed the pinned payment (set only by payment_verification).
    payment_verified_at = models.DateTimeField(null=True, blank=True)
    # Why the latest payment check refused this order, e.g. "AMOUNT_MISMATCH: ...".
    payment_check_error = models.TextField(blank=True, default="")

    # ── SIM fulfilment (apps.orders.sim_fulfilment) ──────────────────────
    # Whether the SIMs this payment bought were activated on Transatel. Set to
    # "pending" when a paid order with SIM plan lines is processed; blank for
    # orders with no SIM plans and for every payment made before this existed,
    # so older orders (some fixed by hand) are never activated automatically.
    SIM_NONE = ""
    SIM_PENDING = "pending"
    SIM_HELD = "held"                # paid, but the supplier write switch is off: waits, nothing sent
    SIM_PROCESSING = "processing"
    SIM_DONE = "done"
    SIM_FAILED = "failed"            # nothing activated; retried automatically up to a limit
    SIM_REVIEW = "needs_review"      # unclear or partial result; a person must check
    SIM_MANUAL = "manual"            # handled by hand by the team
    SIM_STATUS_CHOICES = [
        (SIM_NONE, "Not applicable"),
        (SIM_PENDING, "Pending"),
        (SIM_HELD, "Held (supplier switch off)"),
        (SIM_PROCESSING, "Processing"),
        (SIM_DONE, "Done"),
        (SIM_FAILED, "Failed"),
        (SIM_REVIEW, "Needs review"),
        (SIM_MANUAL, "Handled manually"),
    ]
    sim_status = models.CharField(
        max_length=16, choices=SIM_STATUS_CHOICES, default=SIM_NONE, blank=True, db_index=True
    )
    sim_attempts = models.PositiveSmallIntegerField(default=0)
    sim_attempted_at = models.DateTimeField(null=True, blank=True)
    sim_last_error = models.TextField(blank=True, default="")

    # Order-bound polling credential for the status lookups (Returns Addendum
    # v1.1 Q5, apps/orders/status_access.py). Only the SHA-256 hash is kept.
    status_token_hash = models.CharField(max_length=64, blank=True, default="", editable=False)
    status_token_expires_at = models.DateTimeField(null=True, blank=True, editable=False)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            # One Stripe payment can pay for one order only. Blank (older rows,
            # or an intent that failed to create) is not counted.
            models.UniqueConstraint(
                fields=["stripe_payment_intent_id"],
                condition=~models.Q(stripe_payment_intent_id=""),
                name="orders_checkout_one_order_per_payment_intent",
            ),
        ]

    @classmethod
    def from_db(cls, db, field_names, values):
        instance = super().from_db(db, field_names, values)
        if "stripe_payment_intent_id" in field_names:
            instance._pinned_intent_id = instance.stripe_payment_intent_id
        return instance

    @staticmethod
    def new_order_ref() -> str:
        return "CHK-" + uuid.uuid4().hex[:10].upper()

    def save(self, *args, **kwargs):
        if not self.order_ref:
            self.order_ref = self.new_order_ref()
        pinned = getattr(self, "_pinned_intent_id", "")
        if pinned and self.stripe_payment_intent_id != pinned:
            raise ValueError(
                f"The payment pinned to {self.order_ref} cannot be replaced (U4/G1)."
            )
        super().save(*args, **kwargs)
        self._pinned_intent_id = self.stripe_payment_intent_id

    def __str__(self):
        return f"{self.order_ref} · {self.status}"


class OrderItem(models.Model):
    """One immutable line-level purchase snapshot of a paid checkout
    (Returns CTO Addendum v1.1, Q1 and Q11).

    Written once, by apps/orders/order_items.py, when the order is processed
    after verified payment, or by `manage.py backfill_order_items` for older
    orders. Built only from the order's own stored payload (the server-priced
    cart): never from current catalogue prices, and the payload is never
    changed. Amounts are in minor units (pence) and are what was actually paid:
    the order-wide coupon is allocated pro rata by line gross with
    deterministic penny rounding (Q11).

    A line that can't be resolved, or an order whose lines don't add up to the
    amount charged, is kept with review_status=needs_review (Finance checks
    it); nothing is guessed. Only the review fields may change afterwards.
    """

    class Kind(models.TextChoices):
        PRODUCT = "product", "Device / product"
        PLAN = "plan", "Plan / SIM"
        UNKNOWN = "unknown", "Unknown (review)"

    class Source(models.TextChoices):
        CHECKOUT = "checkout", "Written at payment"
        BACKFILL = "backfill", "Rebuilt from the stored payload"

    class Review(models.TextChoices):
        OK = "ok", "OK"
        NEEDS_REVIEW = "needs_review", "Needs review"
        CONFIRMED = "confirmed", "Checked by Finance"

    REVIEW_FIELDS = frozenset({"review_status", "review_note", "reviewed_by", "reviewed_at"})

    payment = models.ForeignKey(CheckoutPayment, on_delete=models.PROTECT, related_name="items")
    line_no = models.PositiveSmallIntegerField()  # position in the stored cart (information only)
    origin_line_id = models.CharField(max_length=160)  # cartKey (made unique within the order)
    kind = models.CharField(max_length=10, choices=Kind.choices)
    product_variant = models.ForeignKey(
        "products.ProductVariant", on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    plan = models.ForeignKey("plans.Plan", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    sku = models.CharField(max_length=100, blank=True, default="")
    name = models.CharField(max_length=255, blank=True, default="")
    quantity = models.PositiveIntegerField()

    currency = models.CharField(max_length=8, default="gbp")
    unit_list_pence = models.PositiveIntegerField(default=0)      # before verified discounts
    unit_gross_pence = models.PositiveIntegerField(default=0)     # unit price charged before the coupon
    line_gross_pence = models.PositiveIntegerField(default=0)     # unit_gross × quantity
    discount_pence = models.PositiveIntegerField(default=0)       # this line's share of the order coupon
    paid_pence = models.PositiveIntegerField(default=0)           # line_gross − discount (VAT inclusive)
    vat_rate = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    paid_vat_pence = models.PositiveIntegerField(default=0)
    paid_net_pence = models.PositiveIntegerField(default=0)
    delivery_pence = models.PositiveIntegerField(default=0)       # share of the order's delivery charge

    source = models.CharField(max_length=10, choices=Source.choices)
    snapshot_version = models.PositiveSmallIntegerField(default=1)
    provenance = models.JSONField(default=dict, blank=True)  # how each figure was derived

    review_status = models.CharField(max_length=16, choices=Review.choices, default=Review.OK, db_index=True)
    review_note = models.TextField(blank=True, default="")
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["payment_id", "line_no"]
        constraints = [
            models.UniqueConstraint(fields=["payment", "origin_line_id"], name="orders_item_one_per_origin_line"),
            models.UniqueConstraint(fields=["payment", "line_no"], name="orders_item_one_per_position"),
        ]
        permissions = [
            ("review_order_item", "Finance: confirm or annotate an order item snapshot"),
        ]

    def save(self, *args, **kwargs):
        if self.pk is not None:
            fields = set(kwargs.get("update_fields") or ())
            if not fields or not fields <= self.REVIEW_FIELDS:
                raise ValueError("Order items are immutable; only the review fields may change.")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValueError("Order items are never deleted.")

    @property
    def unit_paid_pence(self) -> int:
        """Average paid per unit (floor); per-unit refunds use returns.services.refunds."""
        return self.paid_pence // self.quantity if self.quantity else 0

    def __str__(self):
        return f"{self.payment.order_ref} #{self.line_no} {self.name or self.sku} ×{self.quantity}"


class LineSlotRelease(models.Model):
    """Two-person, audited release of a refunded order's line slots
    (five-line limit, CTO Addendum V1.4 §6.3 and §04 "Refunded, unfulfilled order").

    1. Finance names the order and the Stripe refund. The server checks with
       Stripe that the refund belongs to the order's own payment, succeeded,
       and covers the full amount in the order's currency.
    2. A DIFFERENT person in Operations confirms nothing was provisioned at
       Transatel. The server re-checks the refund and, with the order locked,
       that no line, SIM or activation exists; only then are the slots
       released and the order closed so it can never be activated.

    Anything unclear is escalated and the slots stay held. Rows are never
    edited or deleted by hand (see apps/orders/slot_release.py).
    """

    class Status(models.TextChoices):
        AWAITING_OPERATIONS = "awaiting_operations", "Finance verified — awaiting Operations"
        RELEASED = "released", "Released"
        ESCALATED = "escalated", "Escalated (slots kept)"

    payment = models.ForeignKey(CheckoutPayment, on_delete=models.PROTECT, related_name="slot_releases")
    order_ref = models.CharField(max_length=24, db_index=True)
    status = models.CharField(max_length=24, choices=Status.choices, default=Status.AWAITING_OPERATIONS,
                              db_index=True)
    slots_held = models.PositiveSmallIntegerField(default=0)

    # Step 1: Finance (checked with Stripe).
    refund_id = models.CharField(max_length=255)
    charge_id = models.CharField(max_length=255, blank=True, default="")
    refund_amount_pence = models.PositiveIntegerField(default=0)
    refund_currency = models.CharField(max_length=8, blank=True, default="")
    finance_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    finance_at = models.DateTimeField()
    finance_note = models.TextField(blank=True, default="")

    # Step 2: Operations (a different person).
    operations_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    operations_at = models.DateTimeField(null=True, blank=True)
    supplier_check_reference = models.CharField(max_length=128, blank=True, default="")
    operations_note = models.TextField(blank=True, default="")
    slots_released = models.PositiveSmallIntegerField(default=0)

    escalated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    escalated_at = models.DateTimeField(null=True, blank=True)
    escalation_note = models.TextField(blank=True, default="")

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "line slot release (refund)"
        verbose_name_plural = "line slot releases (refunds)"
        permissions = [
            ("verify_slot_release_refund", "Finance: verify a Stripe refund to release an order's line slots"),
            ("confirm_slot_release_operations",
             "Operations: confirm nothing was provisioned and release an order's line slots"),
        ]
        constraints = [
            # One open or completed release per order; escalated ones may be retried.
            models.UniqueConstraint(
                fields=["payment"], condition=~models.Q(status="escalated"),
                name="orders_one_live_slot_release_per_order",
            ),
        ]

    def __str__(self):
        return f"{self.order_ref} · {self.get_status_display()}"


class StripeWebhookEvent(models.Model):
    """A Stripe checkout webhook event already handled, so a replay or a
    duplicate delivery does nothing (CTO directive v1.3, U4/G1)."""

    event_id = models.CharField(max_length=255, unique=True)
    event_type = models.CharField(max_length=100, blank=True, default="")
    order_ref = models.CharField(max_length=24, blank=True, default="", db_index=True)
    received_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-received_at"]
        verbose_name = "Stripe webhook event"
        verbose_name_plural = "Stripe webhook events"

    def __str__(self):
        return f"{self.event_type} {self.event_id}"
