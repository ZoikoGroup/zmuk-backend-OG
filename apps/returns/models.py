"""Returns, refunds & repairs (CTO ZMUK-RET-DEC-001 v1.0 + Addendum v1.1).

CheckoutPayment → OrderItem
ReturnCase → ReturnItem (order item + quantity) → ReturnEvent (append-only)
ReturnIntake (email/phone notice, kept at its original time)
RefundAllocation (per item / delivery, maker + checker) → StripeRefund
ManualRefundEntry (temporary register while refund recording is off)

One main lifecycle status per case, with SEPARATE tracks for the entitlement
decision, logistics and money (Addendum Q9). There is no generic REJECTED:
a claim that is not upheld ends CLOSED_NOT_UPHELD with a ground, a human
explanation and a review path. Status changes only through
apps/returns/services/cases.py; money only through services/refunds.py.

Nothing here touches SIMs, lines, airtime or the five-line limit (acceptance
test 86): a device return is about the device only.
"""

import secrets

from django.conf import settings
from django.db import models
from django.db.models import Q

_REF_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no 0/O/1/I


def new_reference(prefix: str) -> str:
    """Server-generated, unguessable (60 bits). Never derived from the order."""
    return prefix + "".join(secrets.choice(_REF_ALPHABET) for _ in range(12))


class ReturnIntake(models.Model):
    """A cancellation or fault notice received by email, phone or post (Addendum Q8).

    Recorded at the time received, independently of portal verification. The
    original timestamp, channel, the customer's own words and the agent are
    never changed; verification only adds to it. Order data is not disclosed
    until the person is verified.
    """

    class Channel(models.TextChoices):
        EMAIL = "email", "Email"
        PHONE = "phone", "Phone"
        POST = "post", "Post"
        CHAT = "chat", "Chat"

    class NoticeKind(models.TextChoices):
        CANCELLATION = "cancellation", "Cancellation (change of mind)"
        FAULT = "fault", "Fault / not as described"
        OTHER = "other", "Other / unclear"

    class Verification(models.TextChoices):
        UNVERIFIED = "unverified", "Not verified"
        ORDER_EMAIL_LINK = "order_email_link", "Verified via order-email link"
        ASSISTED = "assisted", "Verified by supervised assisted check"
        FAILED = "failed", "Could not be verified"

    IMMUTABLE = ("received_at", "channel", "notice_kind", "customer_words", "agent", "recorded_at",
                 "source_message_ref")

    reference = models.CharField(max_length=20, unique=True, editable=False)
    received_at = models.DateTimeField()  # when the notice reached Zoiko (the legal notice time)
    channel = models.CharField(max_length=8, choices=Channel.choices)
    notice_kind = models.CharField(max_length=14, choices=NoticeKind.choices)
    customer_words = models.TextField()
    source_message_ref = models.CharField(max_length=200, blank=True, default="")  # mailbox id / call id
    claimed_order_ref = models.CharField(max_length=40, blank=True, default="")  # as stated; unverified
    contact_email = models.EmailField(blank=True, default="")
    contact_phone = models.CharField(max_length=40, blank=True, default="")
    agent = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    recorded_at = models.DateTimeField(auto_now_add=True)

    verification = models.CharField(max_length=20, choices=Verification.choices,
                                    default=Verification.UNVERIFIED, db_index=True)
    verification_evidence = models.TextField(blank=True, default="")
    verification_reason_code = models.CharField(max_length=40, blank=True, default="")
    verified_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True,
                                    related_name="+")
    supervised_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True,
                                      blank=True, related_name="+")
    verified_at = models.DateTimeField(null=True, blank=True)
    payment = models.ForeignKey("orders.CheckoutPayment", on_delete=models.PROTECT, null=True, blank=True,
                                related_name="return_intakes")  # set only once verified

    # Assisted verification is two-step: an agent proposes it, and a DIFFERENT
    # supervisor approves it in their own login (services/intake.py).
    proposal = models.JSONField(default=dict, blank=True)
    proposed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True,
                                    related_name="+")
    proposed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-received_at"]
        permissions = [
            ("record_return_intake", "Customer care: record a return/cancellation notice"),
            ("verify_return_intake", "Customer care: verify the person behind a notice"),
            ("supervise_return_intake", "Customer care supervisor: approve an assisted verification"),
        ]

    def save(self, *args, **kwargs):
        if not self.reference:
            self.reference = new_reference("RIN-")
        if self.pk is not None:
            fields = set(kwargs.get("update_fields") or ())
            if not fields or fields & set(self.IMMUTABLE):
                raise ValueError("The original notice details can never be changed.")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValueError("Return notices are never deleted (retention follows the DPO schedule).")

    def __str__(self):
        return f"{self.reference} · {self.get_channel_display()} {self.received_at:%Y-%m-%d %H:%M}"


class ReturnCase(models.Model):
    class Status(models.TextChoices):
        REQUESTED = "requested", "Requested"
        REVIEW = "review", "In review"
        RETURN_IN_TRANSIT = "return_in_transit", "Return in transit"
        RECEIVED = "received", "Received"
        ASSESSED = "assessed", "Assessed"
        REFUND = "refund", "Refund"
        REPAIR = "repair", "Repair"
        REPLACEMENT = "replacement", "Replacement"
        CLOSED = "closed", "Closed"
        CLOSED_NOT_UPHELD = "closed_not_upheld", "Closed — not upheld"

    class Channel(models.TextChoices):
        PORTAL_GUEST = "portal_guest", "Website (guest link)"
        PORTAL_ACCOUNT = "portal_account", "Website (My Zoiko)"
        ASSISTED = "assisted", "Assisted (email / phone / post)"

    class Reason(models.TextChoices):
        CHANGE_OF_MIND = "change_of_mind", "Change of mind (cancellation)"
        FAULTY = "faulty", "Faulty"
        NOT_AS_DESCRIBED = "not_as_described", "Not as described"
        DAMAGED_IN_TRANSIT = "damaged_in_transit", "Damaged on arrival"
        WRONG_ITEM = "wrong_item", "Wrong item"
        OTHER = "other", "Other"

    class Remedy(models.TextChoices):
        UNDECIDED = "undecided", "Not chosen yet"
        REFUND = "refund", "Refund"
        REPAIR = "repair", "Repair"
        REPLACEMENT = "replacement", "Replacement (like-for-like)"

    class Entitlement(models.TextChoices):
        PENDING = "pending", "Not decided"
        UPHELD = "upheld", "Upheld"
        PARTIALLY_UPHELD = "partially_upheld", "Partially upheld"
        NOT_UPHELD = "not_upheld", "Not upheld"

    class Logistics(models.TextChoices):
        NONE = "none", "None"
        LABEL_SENT = "label_sent", "Label sent"
        IN_TRANSIT = "in_transit", "In transit"
        RECEIVED = "received", "Received"
        QUARANTINED = "quarantined", "Quarantined"
        WITH_REPAIRER = "with_repairer", "With repairer"
        DISPATCHED_BACK = "dispatched_back", "Dispatched back"
        DELIVERED = "delivered", "Delivered"

    class Financial(models.TextChoices):
        NONE = "none", "None"
        APPROVED = "approved", "Approved"
        PENDING = "pending", "Pending"
        PARTIALLY_REFUNDED = "partially_refunded", "Partially refunded"
        SUCCEEDED = "succeeded", "Succeeded"
        FAILED = "failed", "Failed"

    reference = models.CharField(max_length=20, unique=True, editable=False)
    payment = models.ForeignKey("orders.CheckoutPayment", on_delete=models.PROTECT, related_name="return_cases")
    customer = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True,
                                 related_name="return_cases")  # trusted owner when signed in
    channel = models.CharField(max_length=16, choices=Channel.choices)
    intake = models.ForeignKey(ReturnIntake, on_delete=models.PROTECT, null=True, blank=True,
                               related_name="cases")
    reason = models.CharField(max_length=20, choices=Reason.choices)
    customer_description = models.TextField(blank=True, default="")
    requested_remedy = models.CharField(max_length=12, choices=Remedy.choices, default=Remedy.UNDECIDED)
    notice_received_at = models.DateTimeField()  # statutory notice time (intake time when assisted)

    status = models.CharField(max_length=20, choices=Status.choices, default=Status.REQUESTED, db_index=True)
    logistics_status = models.CharField(max_length=16, choices=Logistics.choices, default=Logistics.NONE)
    financial_status = models.CharField(max_length=20, choices=Financial.choices, default=Financial.NONE)

    entitlement = models.CharField(max_length=18, choices=Entitlement.choices, default=Entitlement.PENDING)
    entitlement_ground = models.CharField(max_length=60, blank=True, default="")
    entitlement_explanation = models.TextField(blank=True, default="")  # human explanation for the customer
    decided_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True,
                                   related_name="+")
    decided_at = models.DateTimeField(null=True, blank=True)
    withdrawn = models.BooleanField(default=False)  # customer withdrew before a decision

    # Internal review (Q9): a different assessor; all evidence retained.
    review_count = models.PositiveSmallIntegerField(default=0)
    review_requested_at = models.DateTimeField(null=True, blank=True)
    excluded_assessors = models.JSONField(default=list, blank=True)  # user ids who decided earlier rounds

    # Advisory deadline for the staff queue (services/deadlines.py; never a refusal).
    next_deadline = models.DateField(null=True, blank=True, db_index=True)
    next_deadline_label = models.CharField(max_length=80, blank=True, default="")
    deadline_needs_review = models.BooleanField(default=False)

    idempotency_key = models.CharField(max_length=80, blank=True, default="")
    version = models.PositiveIntegerField(default=1)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True,
                                   related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    closed_at = models.DateTimeField(null=True, blank=True)

    TERMINAL = (Status.CLOSED, Status.CLOSED_NOT_UPHELD)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(fields=["payment", "idempotency_key"], condition=~Q(idempotency_key=""),
                                    name="returns_one_case_per_idempotency_key"),
        ]
        permissions = [
            ("assess_return", "Operations: assess a return and record the entitlement decision"),
            ("manage_return_logistics", "Operations: record labels, receipt, quarantine and repair movements"),
        ]

    def save(self, *args, **kwargs):
        if not self.reference:
            self.reference = new_reference("RET-")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValueError("Return cases are never deleted (retention follows the DPO schedule).")

    @property
    def counts_against_quantity(self) -> bool:
        """Does this case still hold its items against the purchased quantity?"""
        return not (self.status == self.Status.CLOSED_NOT_UPHELD or self.withdrawn)

    def __str__(self):
        return f"{self.reference} · {self.get_status_display()}"


class ReturnItem(models.Model):
    case = models.ForeignKey(ReturnCase, on_delete=models.PROTECT, related_name="items")
    order_item = models.ForeignKey("orders.OrderItem", on_delete=models.PROTECT, related_name="return_items")
    quantity = models.PositiveIntegerField()
    serial_number = models.CharField(max_length=64, blank=True, default="")
    condition_note = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=Q(quantity__gt=0), name="returns_item_quantity_positive"),
            models.UniqueConstraint(fields=["case", "order_item"], name="returns_item_once_per_case"),
        ]


class ReturnEvent(models.Model):
    """Append-only history of every change to a case (and refused attempts)."""

    case = models.ForeignKey(ReturnCase, on_delete=models.PROTECT, related_name="events")
    kind = models.CharField(max_length=40)
    from_status = models.CharField(max_length=20, blank=True, default="")
    to_status = models.CharField(max_length=20, blank=True, default="")
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True,
                              related_name="+")
    actor_role = models.CharField(max_length=30, blank=True, default="")
    reason = models.TextField(blank=True, default="")
    detail = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at", "id"]

    def save(self, *args, **kwargs):
        if self.pk is not None:
            raise ValueError("Return events are append-only.")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValueError("Return events are never deleted.")


class ReturnAccessLink(models.Model):
    """Single-use guest link emailed to the ORDER's own email (Addendum v1.1 Q6).

    Redeeming it proves present control of that inbox — not identity or
    account ownership. Only the SHA-256 of the token is stored. Expires after
    RETURNS_GUEST_LINK_TTL_MINUTES; a redeemed link revokes the order's other
    unused links. Deleted by `purge_return_access` once expired.
    """

    payment = models.ForeignKey("orders.CheckoutPayment", on_delete=models.CASCADE, related_name="return_links")
    token_hash = models.CharField(max_length=64, unique=True)
    sent_to = models.CharField(max_length=254, blank=True, default="")  # masked
    delivered = models.BooleanField(default=False)
    request_ip = models.GenericIPAddressField(null=True, blank=True)
    expires_at = models.DateTimeField(db_index=True)
    used_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)


class ReturnGuestSession(models.Model):
    """The order-scoped guest session created by redeeming a link (Addendum v1.1 Q6).

    The raw secret lives only in an HttpOnly, Secure, SameSite=Strict,
    host-only cookie; the database keeps its hash. One order only, bound to
    the browser that redeemed it, absolute expiry plus idle expiry.
    """

    payment = models.ForeignKey("orders.CheckoutPayment", on_delete=models.CASCADE,
                                related_name="return_guest_sessions")
    link = models.ForeignKey(ReturnAccessLink, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    secret_hash = models.CharField(max_length=64, unique=True)
    user_agent_hash = models.CharField(max_length=64, blank=True, default="")
    expires_at = models.DateTimeField(db_index=True)
    last_used_at = models.DateTimeField()
    revoked_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)


class StripeRefund(models.Model):
    """A Stripe Refund as Stripe last reported it, pinned to the order's own payment.

    Created when Finance records a manual refund (services/refunds.py) or when
    a refund.* webhook names a checkout payment. Its status is always taken
    from Stripe's Refund object, retrieved server-side — never from
    charge.refunded alone (Addendum Q13).
    """

    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        REQUIRES_ACTION = "requires_action", "Requires action"
        SUCCEEDED = "succeeded", "Succeeded"
        FAILED = "failed", "Failed"
        CANCELED = "canceled", "Canceled"

    refund_id = models.CharField(max_length=255, unique=True)
    payment = models.ForeignKey("orders.CheckoutPayment", on_delete=models.PROTECT, related_name="stripe_refunds")
    payment_intent_id = models.CharField(max_length=255)
    charge_id = models.CharField(max_length=255, blank=True, default="")
    amount_pence = models.PositiveIntegerField()
    currency = models.CharField(max_length=8)
    status = models.CharField(max_length=16, choices=Status.choices)
    failure_reason = models.CharField(max_length=120, blank=True, default="")
    case = models.ForeignKey(ReturnCase, on_delete=models.PROTECT, null=True, blank=True,
                             related_name="stripe_refunds")
    recorded_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True,
                                    related_name="+")
    stripe_created_at = models.DateTimeField(null=True, blank=True)
    last_synced_at = models.DateTimeField(auto_now=True)
    last_event_id = models.CharField(max_length=255, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        permissions = [
            ("record_stripe_refund", "Finance: record a manual Stripe refund against approved allocations"),
        ]

    def __str__(self):
        return f"{self.refund_id} · {self.amount_pence}p · {self.status}"


class RefundAllocation(models.Model):
    """How much of a refund belongs to which item (or delivery) — Q11.

    PROPOSED by a Finance maker, APPROVED by a different Finance checker (also
    different from the Operations assessor), then linked to a Stripe refund
    recorded by Finance. Amounts never exceed what was actually paid for the
    item, cumulatively across all cases (checked under row locks).
    """

    class Kind(models.TextChoices):
        ITEM = "item", "Item"
        DELIVERY = "delivery", "Original outbound delivery"

    class Status(models.TextChoices):
        PROPOSED = "proposed", "Proposed (maker)"
        APPROVED = "approved", "Approved (checker)"
        SUBMITTED = "submitted", "Refund submitted to Stripe"
        SUCCEEDED = "succeeded", "Refunded"
        FAILED = "failed", "Refund failed"
        CANCELLED = "cancelled", "Cancelled"

    LIVE = (Status.PROPOSED, Status.APPROVED, Status.SUBMITTED, Status.SUCCEEDED)

    case = models.ForeignKey(ReturnCase, on_delete=models.PROTECT, related_name="refund_allocations")
    kind = models.CharField(max_length=10, choices=Kind.choices, default=Kind.ITEM)
    return_item = models.ForeignKey(ReturnItem, on_delete=models.PROTECT, null=True, blank=True,
                                    related_name="refund_allocations")
    order_item = models.ForeignKey("orders.OrderItem", on_delete=models.PROTECT, related_name="refund_allocations")
    amount_pence = models.PositiveIntegerField()
    currency = models.CharField(max_length=8, default="gbp")
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.PROPOSED, db_index=True)
    basis = models.TextField(blank=True, default="")  # how the amount was worked out

    maker = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    made_at = models.DateTimeField(auto_now_add=True)
    checker = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True,
                                related_name="+")
    checked_at = models.DateTimeField(null=True, blank=True)
    stripe_refund = models.ForeignKey(StripeRefund, on_delete=models.PROTECT, null=True, blank=True,
                                      related_name="allocations")
    note = models.TextField(blank=True, default="")

    class Meta:
        ordering = ["case_id", "id"]
        constraints = [
            models.CheckConstraint(condition=Q(amount_pence__gt=0), name="returns_allocation_positive"),
        ]
        permissions = [
            ("make_refund_allocation", "Finance maker: propose refund amounts"),
            ("check_refund_allocation", "Finance checker: approve refund amounts (different person)"),
        ]


class ManualRefundEntry(models.Model):
    """Temporary controlled register of refunds Finance made by hand in Stripe
    while RETURNS_REFUND_RECORDING_ENABLED is off (Addendum v1.1 Q7).

    It keeps the evidence the full flow would: the refund belongs to the
    order's own payment, it never exceeds what was paid, it was entered by one
    Finance person and checked by a different one (neither of them the
    assessor), and whether it was paid inside the statutory deadline.

    The amount, currency and date always come from Stripe (retrieved
    server-side); the maker also types the amount, and the two must agree.
    Entries are never deleted and the original details never change; only the
    check / query / void fields and Stripe's latest status are updated
    (services/refund_register.py). The register closes to new entries once
    refund recording is switched on; existing entries stay as the audit trail.
    """

    class Status(models.TextChoices):
        ENTERED = "entered", "Entered (awaiting check)"
        QUERIED = "queried", "Queried by the checker"
        CHECKED = "checked", "Checked"
        VOIDED = "voided", "Voided (entered in error)"

    LIVE = (Status.ENTERED, Status.QUERIED, Status.CHECKED)
    IMMUTABLE = ("case", "case_id", "payment", "payment_id", "refund_id", "payment_intent_id", "amount_pence",
                 "currency", "stripe_created_at", "basis", "completes_case", "due_on", "due_rule", "entered_by",
                 "entered_by_id", "entered_at")

    reference = models.CharField(max_length=20, unique=True, editable=False)
    case = models.ForeignKey(ReturnCase, on_delete=models.PROTECT, related_name="manual_refunds")
    payment = models.ForeignKey("orders.CheckoutPayment", on_delete=models.PROTECT, related_name="manual_refunds")

    # From Stripe, never typed in.
    refund_id = models.CharField(max_length=255)
    payment_intent_id = models.CharField(max_length=255)
    amount_pence = models.PositiveIntegerField()
    currency = models.CharField(max_length=8)
    stripe_created_at = models.DateTimeField(null=True, blank=True)  # when the refund was made
    stripe_status = models.CharField(max_length=16, choices=StripeRefund.Status.choices)
    stripe_failure_reason = models.CharField(max_length=120, blank=True, default="")
    stripe_checked_at = models.DateTimeField()  # last time Stripe was asked

    basis = models.TextField()  # how the amount was worked out
    completes_case = models.BooleanField(default=True)  # False: more refunds are expected for this case

    # Statutory deadline at the time of entry (advisory, Q10).
    due_on = models.DateField(null=True, blank=True)
    due_rule = models.CharField(max_length=40, blank=True, default="")
    paid_late = models.BooleanField(null=True, blank=True)  # None: no computed deadline to compare with

    status = models.CharField(max_length=8, choices=Status.choices, default=Status.ENTERED, db_index=True)
    entered_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    entered_at = models.DateTimeField(auto_now_add=True)
    checked_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True,
                                   related_name="+")
    checked_at = models.DateTimeField(null=True, blank=True)
    check_note = models.TextField(blank=True, default="")
    voided_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True,
                                  related_name="+")
    voided_at = models.DateTimeField(null=True, blank=True)
    void_reason = models.TextField(blank=True, default="")

    class Meta:
        ordering = ["-entered_at"]
        constraints = [
            models.CheckConstraint(condition=Q(amount_pence__gt=0), name="returns_manual_refund_positive"),
            # One live entry per Stripe refund; a voided one can be entered again correctly.
            models.UniqueConstraint(fields=["refund_id"], condition=~Q(status="voided"),
                                    name="returns_manual_refund_once"),
        ]

    def save(self, *args, **kwargs):
        if not self.reference:
            self.reference = new_reference("MRR-")
        if self.pk is not None:
            fields = set(kwargs.get("update_fields") or ())
            if not fields or fields & set(self.IMMUTABLE):
                raise ValueError("A register entry's original details can never be changed.")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValueError("Register entries are never deleted (void them instead).")

    def __str__(self):
        return f"{self.reference} · {self.refund_id} · {self.amount_pence}p · {self.status}"
