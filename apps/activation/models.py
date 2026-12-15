import uuid

from django.conf import settings
from django.db import models


class SimActivation(models.Model):
    username = models.CharField(max_length=100)
    email = models.EmailField()

    # No longer written: the code was stored here in plain text. Old values
    # are kept, unchanged, until the DPO decides retention (CTO ZMUK-ACT-001 D10).
    otp = models.CharField(max_length=8, blank=True, default="")
    sim_serial = models.CharField(max_length=25)

    title = models.CharField(max_length=20)

    first_name = models.CharField(max_length=100)
    last_name = models.CharField(max_length=100)

    dob = models.DateField()

    zoiko_package = models.CharField(max_length=100)

    country = models.CharField(max_length=100)
    postcode = models.CharField(max_length=30)
    city = models.CharField(max_length=100)

    address = models.TextField()

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        # Historic form submissions are frozen (CTO ZMUK-ACT-001 D10): nobody
        # edits or deletes them in the admin, and only staff given this
        # permission may view them, until the DPO decides retention.
        permissions = [
            ("view_legacy_activation", "Can view historic Activate-your-SIM form submissions"),
        ]

    def __str__(self):
        return f"{self.first_name} {self.last_name}"


class EmailOtp(models.Model):
    """A one-time 6-digit email verification code.

    We never store the code in plaintext — only a salted hash (via Django's
    password hashers). Flow: request -> verify (sets `verified`) -> the
    activation save consumes it (`is_used`).
    """

    email = models.EmailField(db_index=True)
    code_hash = models.CharField(max_length=128)
    purpose = models.CharField(max_length=30, default="sim_activation")
    # Guest order verification (purpose "activation_guest"): the code is only
    # good for this one order (CTO ZMUK-ACT-001 section 04). Blank otherwise.
    order_ref = models.CharField(max_length=24, blank=True, default="", db_index=True)

    attempts = models.PositiveSmallIntegerField(default=0)
    verified = models.BooleanField(default=False)
    is_used = models.BooleanField(default=False)

    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(
                fields=["email", "purpose", "is_used"],
                name="activ_otp_lookup_idx",
            ),
        ]

    def __str__(self):
        state = "used" if self.is_used else ("verified" if self.verified else "active")
        return f"OTP {self.email} ({state})"


# ── Activate your SIM: status and set-up (CTO ZMUK-ACT-001 v1.0) ─────────────


class OrderAccessGrant(models.Model):
    """A guest's short-lived, read-only pass for ONE paid website order.

    Issued after the guest proves control of the purchase email with a one-time
    code (D4). The raw secret lives only in an HttpOnly cookie; we keep its
    SHA-256 hash. It never grants line ownership, account access or any change:
    only masked status, an ICCID match check and a help request for this order.
    """

    PURPOSE_STATUS = "activation_status"

    uuid = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    secret_hash = models.CharField(max_length=64, unique=True)
    order_ref = models.CharField(max_length=24, db_index=True)
    purpose = models.CharField(max_length=30, default=PURPOSE_STATUS)

    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField(db_index=True)
    revoked_at = models.DateTimeField(null=True, blank=True)
    last_used_at = models.DateTimeField(null=True, blank=True)

    # Bound to the browser that verified (section 04): a copied cookie used
    # from a different browser is refused.
    user_agent_hash = models.CharField(max_length=64, blank=True, default="")
    ip_address = models.GenericIPAddressField(null=True, blank=True)

    sim_match_attempts = models.PositiveSmallIntegerField(default=0)
    sim_matched_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"Pass for {self.order_ref} (expires {self.expires_at:%Y-%m-%d %H:%M})"


class ActivationAssistanceCase(models.Model):
    """A support case raised from the Activate-your-SIM page.

    Created only for a genuine problem (SIM not matching, still pending, data
    that doesn't agree), never for a routine status check (section 02). It
    never activates, claims or retries anything at Transatel. One open case
    per order (or account) and kind: asking again returns the same case.
    """

    class Kind(models.TextChoices):
        SIM_NOT_MATCHED = "sim_not_matched", "SIM number doesn't match the order"
        STILL_PENDING = "still_pending", "SIM still not active"
        SOMETHING_ELSE = "something_else", "Something else"

    class Status(models.TextChoices):
        OPEN = "open", "Open"
        IN_PROGRESS = "in_progress", "In progress"
        RESOLVED = "resolved", "Resolved"
        CLOSED = "closed", "Closed"

    OPEN_STATUSES = (Status.OPEN, Status.IN_PROGRESS)

    class Channel(models.TextChoices):
        GUEST = "guest", "Guest (verified order pass)"
        ACCOUNT = "account", "Signed-in account"

    reference = models.CharField(max_length=20, unique=True, editable=False)
    # The order reference for guest cases and order-specific account cases;
    # "user:<id>" for an account case not tied to one order.
    subject_key = models.CharField(max_length=40, db_index=True)
    order_ref = models.CharField(max_length=24, blank=True, default="", db_index=True)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="activation_assistance_cases",
    )
    channel = models.CharField(max_length=10, choices=Channel.choices)
    kind = models.CharField(max_length=20, choices=Kind.choices)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.OPEN, db_index=True)
    # What the page showed when the case was raised (state codes, match
    # result). Masked: never an ICCID, IMSI, number or email.
    evidence = models.JSONField(default=dict, blank=True)

    handled_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+",
    )
    resolution_note = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["subject_key", "kind"],
                condition=models.Q(status__in=["open", "in_progress"]),
                name="activation_one_open_case_per_subject_kind",
            ),
        ]

    def save(self, *args, **kwargs):
        if not self.reference:
            self.reference = "HELP-" + uuid.uuid4().hex[:10].upper()
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.reference} · {self.get_kind_display()} · {self.get_status_display()}"


class ServiceLiveNotice(models.Model):
    """Outbox for the one "your SIM is active" email per line (D7).

    Created in the same transaction that marks the line ACTIVE (which only
    happens after a Transatel read-back confirms the subscriber is live), so it
    exists exactly when the line really went live. `line` is unique: at most
    one notice per line, ever.
    """

    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        SENDING = "sending", "Sending"
        SENT = "sent", "Sent"
        SKIPPED = "skipped", "Skipped (no verified contact)"
        FAILED = "failed", "Failed (needs a look)"

    line = models.OneToOneField("add_line.Line", on_delete=models.PROTECT, related_name="service_live_notice")
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.PENDING, db_index=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    last_error = models.CharField(max_length=120, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    claimed_at = models.DateTimeField(null=True, blank=True)
    sent_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"Service-live notice for line {self.line_id} · {self.get_status_display()}"
