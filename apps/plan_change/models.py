"""Change or upgrade plan (CTO Engineering Decision v1.0 + Addendum V1.1, 30 Nov 2026).

* `PlanChangePolicy` + `PlanChangeRule` — the Product/Legal-approved matrix of
  which moves are offered, when they start, what happens to the minimum term
  and whether Finance has signed that no charges apply. Approval-gated like
  Switch & Save contract content (draft → approved → published → retired).
* `PlanChangeQuote` — a `CQ-` quote for one line and one target, valid for
  PLAN_CHANGE_QUOTE_MINUTES. Unknown amounts are null, never 0.
* `PlanChangeRequest` — a `CH-` change. One main lifecycle plus two
  independent sub-states, network (supplier) and billing (Finance), which may
  confirm in either order (V1.1 B3). Changes go through
  `services.transitions`, never by assigning a status.
* `PlanChangeEvent` — append-only audit trail.
* `PlanChangeConsent` — immutable record of what the customer accepted.
* `PlanChangeSupplierCommand` — durable outbox row for the supplier action.
  No automated executor exists; nothing is sent to Transatel.
* `dry_run` on quotes, requests and events: permissioned internal testing,
  segregated and without real effect (V1.1 B4).
"""

import secrets
import uuid

from django.conf import settings
from django.db import models
from django.db.models import Q

from apps.add_line.models import Term
from apps.switch.models import ApprovedContent

_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no 0/O/1/I


def _reference(prefix: str) -> str:
    """Random, unguessable, credential-free reference (C1), e.g. CH-25B4-6FJD."""
    body = "".join(secrets.choice(_ALPHABET) for _ in range(8))
    return f"{prefix}-{body[:4]}-{body[4:]}"


def quote_reference() -> str:
    return _reference("CQ")


def change_reference() -> str:
    return _reference("CH")


# ── Approved policy ──────────────────────────────────────────────────────


class PlanChangePolicy(ApprovedContent):
    """One version of the approved plan-change matrix and its customer wording.

    Customers only ever see the newest PUBLISHED version in effect today.
    Internal dry runs may use the newest non-retired version, so a draft can
    be tested before it is approved.
    """

    version = models.CharField(max_length=32, unique=True, help_text="e.g. 2026-12-v1")
    policy_text = models.TextField(blank=True, help_text="Approved contract change policy sentence (Compare plans).")
    new_contract_message = models.TextField(
        blank=True, help_text="Approved warning shown when a change starts a new minimum term.")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "plan change policy"
        verbose_name_plural = "plan change policies"
        permissions = [
            ("approve_planchangepolicy", "Can record Product/Legal approval of a plan change policy"),
            ("publish_planchangepolicy", "Can publish or retire a plan change policy"),
        ]

    def __str__(self):
        return f"Plan change policy {self.version} ({self.get_state_display()})"

    def content_problems(self) -> list[str]:
        problems = []
        if not self.policy_text.strip():
            problems.append("policy_text")
        if not self.new_contract_message.strip():
            problems.append("new_contract_message")
        rules = list(self.rules.all()) if self.pk else []
        if not rules:
            problems.append("rules (at least one)")
        seen = set()
        for rule in rules:
            key = rule.match_key
            if key in seen:
                problems.append(f"rule {rule}: duplicate of another rule")
            seen.add(key)
            problems += [f"rule {rule}: {p}" for p in rule.problems()]
        return problems


class PlanChangeRule(models.Model):
    """One move in the matrix. Blank "from" fields match any current plan / term;
    the most specific matching rule wins."""

    class Timing(models.TextChoices):
        NEXT_RENEWAL = "next_renewal", "At the next verified renewal date"
        CONTRACT_END = "contract_end", "The day after the minimum term ends"

    class ContractTreatment(models.TextChoices):
        KEEP_END_DATE = "keep_end_date", "Keep the current minimum-term end date (same term only)"
        NEW_CONTRACT = "new_contract", "Start a new minimum term (separately accepted)"
        NO_MINIMUM_TERM = "no_minimum_term", "No minimum term (30-day plan)"

    policy = models.ForeignKey(PlanChangePolicy, on_delete=models.CASCADE, related_name="rules")
    from_plan = models.ForeignKey(
        "plans.Plan", on_delete=models.PROTECT, null=True, blank=True, related_name="+",
        help_text="Blank = any current plan.")
    from_term = models.CharField(max_length=3, choices=Term.choices, blank=True, help_text="Blank = any current term.")
    to_plan = models.ForeignKey("plans.Plan", on_delete=models.PROTECT, related_name="+")
    to_term = models.CharField(max_length=3, choices=Term.choices)

    allowed = models.BooleanField(default=False)
    timing = models.CharField(max_length=16, choices=Timing.choices, blank=True)
    contract_treatment = models.CharField(max_length=16, choices=ContractTreatment.choices, blank=True)
    charges_not_applicable = models.BooleanField(
        null=True, blank=True,
        help_text="Yes only with Finance's signed confirmation that no exit, part-period or upfront charge "
                  "applies to this move. Blank = unknown, which blocks self-service.")
    reason_code = models.SlugField(max_length=48, blank=True, help_text="e.g. downgrade_in_contract")
    customer_reason = models.TextField(blank=True, help_text="Approved wording shown when this move isn't offered.")

    class Meta:
        ordering = ["policy_id", "to_plan_id", "to_term", "pk"]

    def __str__(self):
        source = f"{self.from_plan or 'any plan'} {self.from_term or 'any term'}"
        return f"{source} → {self.to_plan} {self.to_term}"

    @property
    def match_key(self):
        return (self.from_plan_id, self.from_term, self.to_plan_id, self.to_term)

    @property
    def specificity(self) -> int:
        return (2 if self.from_plan_id else 0) + (1 if self.from_term else 0)

    def problems(self) -> list[str]:
        out = []
        if not self.allowed:
            if not self.customer_reason.strip():
                out.append("a move that isn't offered needs the approved customer reason")
            return out
        if not self.timing:
            out.append("timing")
        if not self.contract_treatment:
            out.append("contract treatment")
        if self.to_term == Term.DAYS_30 and self.contract_treatment != self.ContractTreatment.NO_MINIMUM_TERM:
            out.append("a 30-day target has no minimum term")
        if self.to_term != Term.DAYS_30 and self.contract_treatment == self.ContractTreatment.NO_MINIMUM_TERM:
            out.append("a 12/24-month target has a minimum term")
        if self.contract_treatment == self.ContractTreatment.KEEP_END_DATE and self.from_term != self.to_term:
            out.append("keeping the end date is only for a move within the same term (set 'from term')")
        return out


# ── Quote ────────────────────────────────────────────────────────────────


class PlanChangeQuote(models.Model):
    reference = models.CharField(max_length=16, unique=True, default=quote_reference, editable=False)
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    line = models.ForeignKey("add_line.Line", on_delete=models.PROTECT, related_name="plan_change_quotes")
    policy = models.ForeignKey(PlanChangePolicy, on_delete=models.PROTECT, related_name="+")
    ledger_record = models.ForeignKey(
        "line_ledger.LineCommercialRecord", on_delete=models.PROTECT, related_name="+")
    from_plan = models.ForeignKey("plans.Plan", on_delete=models.PROTECT, null=True, related_name="+")
    from_term = models.CharField(max_length=3, choices=Term.choices)
    to_plan = models.ForeignKey("plans.Plan", on_delete=models.PROTECT, related_name="+")
    to_term = models.CharField(max_length=3, choices=Term.choices)

    current_amount = models.DecimalField(max_digits=8, decimal_places=2)
    proposed_amount = models.DecimalField(max_digits=8, decimal_places=2)
    effective_date = models.DateField()
    new_contract = models.BooleanField()
    self_service_allowed = models.BooleanField()
    block_code = models.CharField(max_length=32, blank=True)

    body = models.JSONField(help_text="The quote exactly as shown to the customer.")
    quote_hash = models.CharField(max_length=64)
    dry_run = models.BooleanField(default=False, db_index=True)
    expires_at = models.DateTimeField()
    used_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.reference}{' (dry run)' if self.dry_run else ''}"


# ── Change request ───────────────────────────────────────────────────────


class PlanChangeRequest(models.Model):
    class Status(models.TextChoices):
        CUSTOMER_ACCEPTED = "CUSTOMER_ACCEPTED", "Customer accepted"
        SCHEDULED = "SCHEDULED", "Scheduled"
        SUPPLIER_PENDING = "SUPPLIER_PENDING", "Waiting for the network partner"
        BILLING_PENDING = "BILLING_PENDING", "Waiting for the billing check"
        EFFECTIVE = "EFFECTIVE", "Effective"
        MANUAL_REVIEW = "MANUAL_REVIEW", "Manual review"
        BLOCKED = "BLOCKED", "Blocked"
        CANCELLED = "CANCELLED", "Cancelled"
        FAILED = "FAILED", "Failed (plan unchanged)"

    TERMINAL = (Status.EFFECTIVE, Status.CANCELLED, Status.FAILED)

    class SupplierState(models.TextChoices):
        NOT_STARTED = "not_started", "Not started"
        WAITING = "waiting", "Waiting for confirmation"
        CONFIRMED = "confirmed", "Confirmed"
        FAILED = "failed", "Failed"

    class BillingState(models.TextChoices):
        NOT_STARTED = "not_started", "Not started"
        WAITING = "waiting", "Waiting for Finance"
        APPROVED = "approved", "Approved"
        REJECTED = "rejected", "Rejected"

    reference = models.CharField(max_length=16, unique=True, default=change_reference, editable=False)
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    line = models.ForeignKey("add_line.Line", on_delete=models.PROTECT, related_name="plan_change_requests")
    quote = models.OneToOneField(PlanChangeQuote, on_delete=models.PROTECT, related_name="request")

    status = models.CharField(max_length=20, choices=Status.choices, db_index=True)
    supplier_state = models.CharField(
        max_length=12, choices=SupplierState.choices, default=SupplierState.NOT_STARTED, db_index=True)
    billing_state = models.CharField(
        max_length=12, choices=BillingState.choices, default=BillingState.NOT_STARTED, db_index=True)
    status_reason = models.CharField(max_length=255, blank=True, help_text="Why it is in review, blocked or failed.")

    effective_date = models.DateField(help_text="Authorised effective date (UK).")
    cancel_cutoff_at = models.DateTimeField(help_text="Customer cancellation closes here; supplier work starts.")
    network_effective_at = models.DateTimeField(null=True, blank=True)
    commercial_effective_at = models.DateTimeField(null=True, blank=True)
    network_confirmed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True, related_name="+")
    billing_approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True, related_name="+")

    # Typed by staff in admin before using an action (evidence is required).
    network_evidence = models.CharField(
        max_length=255, blank=True, help_text="Auriga ticket / supplier correlation ID proving the network change.")
    billing_evidence = models.CharField(
        max_length=255, blank=True, help_text="Billing / ledger record proving the new price is posted.")
    ops_note = models.TextField(blank=True)

    # Consecutive scheduler errors on this change; at the limit it goes to
    # MANUAL_REVIEW (the exception queue) instead of being retried forever.
    scheduler_failures = models.PositiveSmallIntegerField(default=0)

    dry_run = models.BooleanField(default=False, db_index=True)
    version = models.PositiveIntegerField(default=1)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            # One open plan change per line (the line lock also enforces this
            # across SIM changes and transfers). Dry runs are counted apart,
            # so a test never blocks the customer's real request.
            models.UniqueConstraint(
                fields=["line", "dry_run"], condition=~Q(status__in=["EFFECTIVE", "CANCELLED", "FAILED"]),
                name="plan_change_one_open_request_per_line",
            ),
        ]
        permissions = [
            ("operate_plan_change", "Can operate plan changes (network confirmation, review, cancel)"),
            ("approve_plan_change_billing", "Can approve or reject the billing check (Finance)"),
            ("dry_run_plan_change", "Can run plan changes as internal dry runs"),
        ]

    def __str__(self):
        return f"{self.reference} · {self.get_status_display()}{' (dry run)' if self.dry_run else ''}"

    @property
    def is_terminal(self) -> bool:
        return self.status in self.TERMINAL


class PlanChangeEvent(models.Model):
    request = models.ForeignKey(PlanChangeRequest, on_delete=models.PROTECT, related_name="events")
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True,
                              related_name="+")
    actor_role = models.CharField(max_length=32, blank=True)
    kind = models.CharField(max_length=48)
    status_before = models.CharField(max_length=20, blank=True)
    status_after = models.CharField(max_length=20, blank=True)
    detail = models.JSONField(default=dict, blank=True)
    dry_run = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["created_at", "pk"]

    def __str__(self):
        return f"{self.kind} {self.status_before}→{self.status_after}"


class PlanChangeConsent(models.Model):
    """What the customer accepted, frozen at submission."""

    request = models.OneToOneField(PlanChangeRequest, on_delete=models.PROTECT, related_name="consent")
    consent_version = models.CharField(max_length=32)
    consent_statement = models.TextField()
    quote_hash = models.CharField(max_length=64)
    documents = models.JSONField(default=list, help_text="[{type, version, opened_at}] the customer was given.")
    accepted_at = models.DateTimeField()
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    user_agent = models.CharField(max_length=255, blank=True)

    def save(self, *args, **kwargs):
        if self.pk:
            raise ValueError("A consent record can't be changed.")
        super().save(*args, **kwargs)


class PlanChangeDocumentOpen(models.Model):
    """The customer opened one contract document for a quote (server-recorded)."""

    quote = models.ForeignKey(PlanChangeQuote, on_delete=models.PROTECT, related_name="document_opens")
    document_type = models.CharField(max_length=32)
    document_version = models.CharField(max_length=32)
    opened_at = models.DateTimeField(auto_now_add=True)


class PlanChangeSupplierCommand(models.Model):
    """Outbox row for the network change (V1.1 §05). Created when supplier work
    starts; acknowledged only by recorded evidence. Never sent automatically."""

    class Channel(models.TextChoices):
        MANUAL_AURIGA = "manual_auriga", "Manual (Auriga, approved pilot)"
        API = "api", "Supplier API"

    class Status(models.TextChoices):
        PENDING = "PENDING", "Waiting to be carried out"
        ACKNOWLEDGED = "ACKNOWLEDGED", "Confirmed by the network"
        UNKNOWN = "UNKNOWN", "Outcome unknown (reconcile before any retry)"
        FAILED = "FAILED", "Failed"
        CANCELLED = "CANCELLED", "Cancelled before execution"

    uuid = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    request = models.ForeignKey(PlanChangeRequest, on_delete=models.PROTECT, related_name="commands")
    channel = models.CharField(max_length=16, choices=Channel.choices, default=Channel.MANUAL_AURIGA)
    idempotency_key = models.CharField(max_length=64, unique=True)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PENDING, db_index=True)
    correlation_id = models.CharField(max_length=128, blank=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(fields=["request"], condition=Q(status__in=["PENDING", "UNKNOWN"]),
                                    name="plan_change_one_open_command_per_request"),
        ]
