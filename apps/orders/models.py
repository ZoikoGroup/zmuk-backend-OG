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

    # ── SIM fulfilment (apps.orders.sim_fulfilment) ──────────────────────
    # Whether the SIMs this payment bought were activated on Transatel. Set to
    # "pending" when a paid order with SIM plan lines is processed; blank for
    # orders with no SIM plans and for every payment made before this existed,
    # so older orders (some fixed by hand) are never activated automatically.
    SIM_NONE = ""
    SIM_PENDING = "pending"
    SIM_PROCESSING = "processing"
    SIM_DONE = "done"
    SIM_FAILED = "failed"            # nothing activated; retried automatically up to a limit
    SIM_REVIEW = "needs_review"      # unclear or partial result; a person must check
    SIM_MANUAL = "manual"            # handled by hand by the team
    SIM_STATUS_CHOICES = [
        (SIM_NONE, "Not applicable"),
        (SIM_PENDING, "Pending"),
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

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]

    @staticmethod
    def new_order_ref() -> str:
        return "CHK-" + uuid.uuid4().hex[:10].upper()

    def save(self, *args, **kwargs):
        if not self.order_ref:
            self.order_ref = self.new_order_ref()
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.order_ref} · {self.status}"
