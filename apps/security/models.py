from django.db import models
from django.conf import settings


class UserSecurity(models.Model):
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="security",
    )
    two_fa_enabled = models.BooleanField(default=False)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"{self.user} • 2FA={'on' if self.two_fa_enabled else 'off'}"


class AccountSecurityEvent(models.Model):
    """A security-relevant change to an account (CT-005 CTO response §7, §10.1).

    Recorded automatically by `apps.security.signals` whenever the password,
    email, phone number or an address changes, whichever code path saved it.
    Only the fact and time of the change are kept, never the old or new value.
    Risk checks (e.g. SIM type change) read these through
    `apps.security.services.recent_changes`.
    """

    class Kind(models.TextChoices):
        PASSWORD_CHANGED = "password_changed", "Password changed"
        EMAIL_CHANGED = "email_changed", "Email changed"
        PHONE_CHANGED = "phone_changed", "Phone number changed"
        BILLING_ADDRESS_CHANGED = "billing_address_changed", "Billing address changed"
        DELIVERY_ADDRESS_CHANGED = "delivery_address_changed", "Delivery address changed"

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="security_events",
    )
    kind = models.CharField(max_length=32, choices=Kind.choices, db_index=True)
    occurred_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-occurred_at"]
        indexes = [models.Index(fields=["user", "occurred_at"])]

    def __str__(self):
        return f"{self.user} · {self.get_kind_display()} @ {self.occurred_at:%Y-%m-%d %H:%M}"


class SessionRevocation(models.Model):
    """One "sign out of all devices" (CT-004 CTO V1.2 §7, Q4).

    Login uses one DRF token per account, shared by every device and checked
    against the database on each request, so deleting it signs the account
    out everywhere at once. This row is the audit record: who asked, why and
    how many tokens were removed. Rows are never edited or deleted.

    Security staff sign a customer out by adding one of these in Django admin
    (needs the "add sign-out record" permission); see `apps.security.sessions`.
    """

    class Source(models.TextChoices):
        CUSTOMER = "customer", "Customer: sign out all devices"
        PASSWORD_RESET = "password_reset", "Password reset"
        SECURITY_STAFF = "security_staff", "Security staff"

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="session_revocations",
    )
    source = models.CharField(max_length=20, choices=Source.choices, db_index=True)
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="session_revocations_made",
        help_text="Who did it: the customer, or the staff member.",
    )
    reason = models.TextField(blank=True)
    tokens_revoked = models.PositiveSmallIntegerField(default=0)
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    user_agent = models.CharField(max_length=200, blank=True)
    customer_notified = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "sign-out record"
        verbose_name_plural = "sign-out records (sign out all devices)"

    def __str__(self):
        return f"{self.user} signed out everywhere ({self.get_source_display()}) @ {self.created_at:%Y-%m-%d %H:%M}"


class SuspiciousReport(models.Model):
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="suspicious_reports",
    )
    note = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"Report by {self.user} @ {self.created_at:%Y-%m-%d %H:%M}"
