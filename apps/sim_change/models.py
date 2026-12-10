"""Data model for Change SIM type (Closing Task 05, physical SIM <-> eSIM).

Follows the CTO Engineering Response v2.0 and Decision Addendum v2.1
(both 26 Nov 2026; v2.1 takes precedence where they differ):

* `SimTypeChangeCase` is one request to move a line to the other SIM type.
  The number, plan, add-ons, allowance and billing stay the same; only the SIM
  changes, and only after the supplier confirms it (v2.0 §4.1).
  Since CT-004 (CTO Decision v1.1 Q7) the same case also carries a same-type
  SIM REPLACEMENT (`case_kind`), with a `replacement_reason`, the same
  lifecycle, locks, stock, maker-checker and supplier read-back.
* One primary lifecycle (`status`) for both directions. Physical delivery and
  eSIM installation are tracked separately in `physical_fulfilment` and
  `esim_fulfilment` (v2.1 B1). Supplier binding, installation access and
  handset connectivity are separate milestones.
* State changes go through `services.transitions`, never by assigning a
  status. Every change bumps `version` and writes an append-only
  `SimTypeChangeEvent`.
* `ProviderCommand` is one supplier action (SIM_CARD_SWAP only — never
  new-subscriber activation, MSISDN swap or porting). In Phase 1 it is the
  Network Ops work item: authorised by one person, executed in Auriga by an
  authorised executor, never by the person who verified the customer (v2.1 A3).
* `SupplierVerificationEvidence` is the fresh supplier read that proves the
  new SIM is bound; it is the only thing that can confirm a swap.
* `StepUpGrant` is the recorded identity verification for one case and one
  purpose (v2.1 A3 contract). Password re-entry alone never creates one.
* `LineOperationLock` stops a SIM change, a port, a suspension or a Task 04
  replacement running on the same line at once.
* `SwapSimStock` is the dedicated, supplier-recognised replacement stock
  (v2.1 B4); Sales SIMs never enter it.
* Every row carries the server-controlled tenant (v2.1 B2).

Sensitive identifiers are stored as keyed HMAC fingerprints or encrypted
text, never in plain columns. Nothing here talks to Transatel.
"""

import uuid

from django.conf import settings
from django.db import models
from django.db.models import Q

from apps.add_line.models import SimType


def current_tenant() -> str:
    """Tenant from server configuration, never from a request (v2.1 B2)."""
    return getattr(settings, "SIM_CHANGE_TENANT", "ZMUK")


def tenant_field():
    return models.CharField(max_length=16, default=current_tenant, editable=False, db_index=True)


class CaseKind(models.TextChoices):
    """What a case does (CT-004 CTO Decision v1.1 Q7).

    * TYPE_CHANGE: CT-005, physical SIM <-> eSIM (cross-format).
    * REPLACEMENT: CT-004, a new SIM of the SAME type on the same line
      (physical -> physical, eSIM -> eSIM). Number, plan and billing unchanged.
    """

    TYPE_CHANGE = "TYPE_CHANGE", "SIM type change (CT-005)"
    REPLACEMENT = "REPLACEMENT", "SIM replacement (CT-004)"


class ReplacementReason(models.TextChoices):
    """Why a replacement was asked for (CT-004 spec §03). Blank for type changes."""

    DAMAGED = "damaged", "Damaged / not working"
    LOST = "lost", "Lost SIM"
    STOLEN = "stolen", "Stolen SIM / phone"
    DELETED_ESIM = "deleted_esim", "Deleted eSIM"
    OTHER = "other", "Other (assisted only)"


class Direction(models.TextChoices):
    PSIM_TO_ESIM = "psim_to_esim", "Physical SIM to eSIM"
    ESIM_TO_PSIM = "esim_to_psim", "eSIM to physical SIM"
    # Same-type replacement (CT-004).
    PSIM_TO_PSIM = "psim_to_psim", "Physical SIM to new physical SIM"
    ESIM_TO_ESIM = "esim_to_esim", "eSIM to new eSIM"

    @classmethod
    def for_types(cls, from_type: str, to_type: str) -> "Direction":
        """Direction of a SIM TYPE CHANGE. Same type is not a type change."""
        if from_type == SimType.PSIM and to_type == SimType.ESIM:
            return cls.PSIM_TO_ESIM
        if from_type == SimType.ESIM and to_type == SimType.PSIM:
            return cls.ESIM_TO_PSIM
        raise ValueError(f"no SIM type change from {from_type!r} to {to_type!r}")

    @classmethod
    def for_replacement(cls, sim_type: str) -> "Direction":
        """Direction of a same-type REPLACEMENT."""
        if sim_type == SimType.PSIM:
            return cls.PSIM_TO_PSIM
        if sim_type == SimType.ESIM:
            return cls.ESIM_TO_ESIM
        raise ValueError(f"no SIM replacement for SIM type {sim_type!r}")

    @classmethod
    def for_case(cls, kind: str, from_type: str, to_type: str) -> "Direction":
        if kind == CaseKind.REPLACEMENT:
            if from_type != to_type:
                raise ValueError("a replacement keeps the same SIM type")
            return cls.for_replacement(from_type)
        return cls.for_types(from_type, to_type)


TYPE_CHANGE_DIRECTIONS = (Direction.PSIM_TO_ESIM, Direction.ESIM_TO_PSIM)
REPLACEMENT_DIRECTIONS = (Direction.PSIM_TO_PSIM, Direction.ESIM_TO_ESIM)


class StatusSource(models.TextChoices):
    CUSTOMER = "customer", "Customer"
    SUPPORT = "support", "Support / Network Ops"
    SYSTEM = "system", "System"
    SUPPLIER_EVENT = "supplier_event", "Supplier event"
    SUPPLIER_POLL = "supplier_poll", "Supplier read"


class ActionOwner(models.TextChoices):
    NONE = "", "Nobody"
    CUSTOMER = "customer", "Customer"
    SUPPORT = "support", "Support"
    NETWORK_OPS = "network_ops", "Network Ops"
    SECURITY = "security", "Security"
    SUPPLIER = "supplier", "Supplier"


class PhysicalFulfilment(models.TextChoices):
    """Physical SIM delivery (v2.1 B1). Blank = not started yet."""

    NOT_STARTED = "", "Not started"
    NOT_REQUIRED = "NOT_REQUIRED", "Not required"
    AWAITING_DISPATCH = "AWAITING_DISPATCH", "Awaiting dispatch"
    SHIPPED = "SHIPPED", "Shipped"
    DELIVERED = "DELIVERED", "Courier reports delivered"
    RECEIPT_CONFIRMED = "RECEIPT_CONFIRMED", "Customer confirmed receipt"
    EXCEPTION = "EXCEPTION", "Delivery exception"


class EsimFulfilment(models.TextChoices):
    """eSIM installation (v2.1 B1). Blank = not started yet."""

    NOT_STARTED = "", "Not started"
    NOT_REQUIRED = "NOT_REQUIRED", "Not required"
    PROFILE_AVAILABLE = "PROFILE_AVAILABLE", "Profile available at supplier"
    ACCESS_READY = "ACCESS_READY", "Secure access ready"
    ACCESS_ISSUED = "ACCESS_ISSUED", "Secure access issued"
    INSTALLATION_REPORTED = "INSTALLATION_REPORTED", "Customer reported installation"
    INSTALLATION_VERIFIED = "INSTALLATION_VERIFIED", "Installation verified"
    EXCEPTION = "EXCEPTION", "Installation exception"


class SimTypeChangeCase(models.Model):
    """One request to change a line's SIM type (v2.0 §6–§7, v2.1 B1)."""

    class Status(models.TextChoices):
        REQUESTED = "REQUESTED", "Requested"
        ELIGIBILITY_PENDING = "ELIGIBILITY_PENDING", "Checking eligibility"
        VERIFY_REQUIRED = "VERIFY_REQUIRED", "Identity verification required"
        VERIFIED = "VERIFIED", "Identity verified"
        QUOTED = "QUOTED", "Quoted"
        AWAITING_CONFIRMATION = "AWAITING_CONFIRMATION", "Awaiting customer confirmation"
        CASE_ACCEPTED = "CASE_ACCEPTED", "Request accepted"
        STOCK_RESERVED = "STOCK_RESERVED", "Replacement SIM reserved"
        PROVIDER_PENDING = "PROVIDER_PENDING", "Approved, waiting for supplier action"
        SWAP_IN_PROGRESS = "SWAP_IN_PROGRESS", "Swap in progress"
        SUPPLIER_BINDING_CONFIRMED = "SUPPLIER_BINDING_CONFIRMED", "Supplier confirmed new SIM"
        SERVICE_READY = "SERVICE_READY", "Service ready on new SIM"
        CLOSED = "CLOSED", "Closed"
        # Exceptions
        HOLD_FRAUD = "HOLD_FRAUD", "On hold: fraud review"
        HOLD_CUSTOMER = "HOLD_CUSTOMER", "On hold: waiting for customer"
        # Enhanced review of a physical SIM handover: missing or mismatched
        # courier evidence, recent address change, fraud flag (CT-004 V1.2 §5 D).
        # Leaving it needs two different staff (shared receipt check).
        HOLD_REVIEW = "HOLD_REVIEW", "On hold: enhanced review"
        SUPPORT_REQUIRED = "SUPPORT_REQUIRED", "Support required"
        RECONCILIATION_REQUIRED = "RECONCILIATION_REQUIRED", "Supplier status being checked"
        FAILED = "FAILED", "Failed"
        CANCELLED = "CANCELLED", "Cancelled"

    TERMINAL_STATUSES = (Status.CLOSED, Status.FAILED, Status.CANCELLED)
    HOLD_STATUSES = (
        Status.HOLD_FRAUD, Status.HOLD_CUSTOMER, Status.SUPPORT_REQUIRED, Status.RECONCILIATION_REQUIRED,
        Status.HOLD_REVIEW,
    )

    uuid = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    tenant = tenant_field()
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="sim_type_changes"
    )
    line = models.ForeignKey(
        "add_line.Line", on_delete=models.PROTECT, related_name="sim_type_changes"
    )
    case_kind = models.CharField(
        max_length=16, choices=CaseKind.choices, default=CaseKind.TYPE_CHANGE, db_index=True,
    )
    # Replacements only; blank for type changes (enforced by a constraint).
    replacement_reason = models.CharField(max_length=16, choices=ReplacementReason.choices, blank=True, default="")
    direction = models.CharField(max_length=16, choices=Direction.choices)
    from_type = models.CharField(max_length=4, choices=SimType.choices)
    to_type = models.CharField(max_length=4, choices=SimType.choices)
    old_sim = models.ForeignKey(
        "sims.Sim", on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    # Reserved Swap SIM; null until STOCK_RESERVED.
    new_sim = models.ForeignKey(
        "sims.Sim", on_delete=models.PROTECT, null=True, blank=True, related_name="sim_type_change_cases"
    )

    status = models.CharField(
        max_length=32, choices=Status.choices, default=Status.REQUESTED, db_index=True
    )
    # Bumped on every change; a stale writer's compare-and-set fails.
    version = models.PositiveIntegerField(default=1)
    status_source = models.CharField(max_length=16, choices=StatusSource.choices, default=StatusSource.CUSTOMER)
    action_owner = models.CharField(max_length=16, choices=ActionOwner.choices, blank=True, default="")
    # Where a hold came from, so it can resume to the same point.
    held_from_status = models.CharField(max_length=32, choices=Status.choices, blank=True, default="")

    # ── Separate fulfilment tracks (v2.1 B1) ──
    physical_fulfilment = models.CharField(
        max_length=20, choices=PhysicalFulfilment.choices, blank=True, default=PhysicalFulfilment.NOT_STARTED,
    )
    esim_fulfilment = models.CharField(
        max_length=24, choices=EsimFulfilment.choices, blank=True, default=EsimFulfilment.NOT_STARTED,
    )
    # Manual courier tracking for the assisted launch (v2.1 B5).
    carrier = models.CharField(max_length=64, blank=True, default="")
    tracking_reference = models.CharField(max_length=64, blank=True, default="")
    dispatched_at = models.DateTimeField(null=True, blank=True)
    dispatch_source = models.CharField(max_length=32, blank=True, default="")
    dispatched_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    # Signed-in customer's confirmation that the case-linked parcel arrived
    # (CT-004 V1.2 §5 C). One input to the shared receipt check, not proof alone.
    receipt_confirmed_at = models.DateTimeField(null=True, blank=True)
    receipt_confirmed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )

    # Redacted picture of what must not change: plan, term, line status and
    # fingerprints of MSISDN / old ICCID. No raw identifiers.
    before_snapshot = models.JSONField(default=dict, blank=True)
    risk_flags = models.JSONField(default=list, blank=True)
    fraud_case_reference = models.CharField(max_length=64, blank=True, default="")
    supplier_correlation_id = models.CharField(max_length=128, blank=True, default="", db_index=True)

    # ── Quote (no fee is collected until Commercial approves, v2.1 §4.5) ──
    quote = models.JSONField(default=dict, blank=True)
    quote_version = models.CharField(max_length=32, blank=True, default="")
    quote_hash = models.CharField(max_length=64, blank=True, default="")
    quote_expires_at = models.DateTimeField(null=True, blank=True)
    currency = models.CharField(max_length=3, default="GBP")
    fee_gross = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    vat_amount = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    refund_state = models.CharField(max_length=16, blank=True, default="")
    payment_intent_id = models.CharField(max_length=255, blank=True, default="")

    # Physical SIM only: validated, structured UK delivery snapshot, encrypted
    # (services.address). The fingerprint lets us compare addresses without
    # decrypting them.
    class AddressSource(models.TextChoices):
        NONE = "", "Not set"
        ON_FILE = "on_file", "Address on file"
        NEW = "new", "New address (enhanced review)"

    delivery_snapshot_encrypted = models.TextField(blank=True, default="")
    delivery_address_fingerprint = models.CharField(max_length=64, blank=True, default="")
    delivery_address_source = models.CharField(
        max_length=8, choices=AddressSource.choices, blank=True, default=AddressSource.NONE,
    )
    # What the customer agreed to: wording version, time, IP, user agent.
    consent = models.JSONField(default=dict, blank=True)

    # Set when the swap was executed at the supplier (Auriga or API). After
    # this the case can no longer simply be cancelled.
    supplier_submitted_at = models.DateTimeField(null=True, blank=True)
    approved_at = models.DateTimeField(null=True, blank=True)
    binding_confirmed_at = models.DateTimeField(null=True, blank=True)
    service_ready_at = models.DateTimeField(null=True, blank=True)
    closed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "SIM type change case"
        # Staff steps (v2.1 A3). Grouped into roles by services.roles.
        permissions = [
            ("verify_customer", "Can record customer identity verification"),
            ("approve_verification", "Can approve a high-risk verification (second person)"),
            ("authorise_swap", "Can authorise a SIM card swap"),
            ("execute_swap", "Can record an executed Auriga SIM card swap"),
            ("manage_fulfilment", "Can record SIM dispatch and delivery"),
            ("manage_stock", "Can reserve and quarantine Swap SIMs"),
            ("review_fraud", "Can review fraud holds and delivery address reviews"),
            ("manage_cases", "Can cancel requests and release support holds"),
            ("check_courier", "Can record a check of the courier's tracking record"),
        ]
        constraints = [
            # One open case per line.
            models.UniqueConstraint(
                fields=["tenant", "line"],
                condition=~Q(status__in=["CLOSED", "FAILED", "CANCELLED"]),
                name="sim_change_one_open_case_per_line",
            ),
            # A reserved SIM backs at most one open case.
            models.UniqueConstraint(
                fields=["new_sim"],
                condition=Q(new_sim__isnull=False) & ~Q(status__in=["CLOSED", "FAILED", "CANCELLED"]),
                name="sim_change_one_open_case_per_new_sim",
            ),
            # A type change moves to the other type; a replacement keeps it
            # (replaces the old `sim_change_types_differ`, CT-004 v1.1 Q7).
            models.CheckConstraint(
                condition=(
                    Q(case_kind="TYPE_CHANGE") & ~Q(from_type=models.F("to_type"))
                    & Q(direction__in=["psim_to_esim", "esim_to_psim"])
                ) | (
                    Q(case_kind="REPLACEMENT") & Q(from_type=models.F("to_type"))
                    & Q(direction__in=["psim_to_psim", "esim_to_esim"])
                ),
                name="sim_change_kind_matches_types",
            ),
            # Only replacements carry a reason, and every replacement has one.
            models.CheckConstraint(
                condition=(Q(case_kind="TYPE_CHANGE") & Q(replacement_reason=""))
                | (Q(case_kind="REPLACEMENT") & ~Q(replacement_reason="")),
                name="sim_change_reason_only_for_replacement",
            ),
        ]

    def __str__(self):
        return f"{self.uuid} · {self.get_direction_display()} · {self.status}"

    @property
    def is_open(self) -> bool:
        return self.status not in self.TERMINAL_STATUSES

    @property
    def is_replacement(self) -> bool:
        return self.case_kind == CaseKind.REPLACEMENT

    @property
    def step_up_purpose(self) -> str:
        """The StepUpGrant purpose that verifies this kind of case."""
        if self.is_replacement:
            return StepUpGrant.Purpose.SIM_REPLACEMENT
        return StepUpGrant.Purpose.SIM_TYPE_CHANGE

    @property
    def lock_operation(self) -> str:
        """The LineOperationLock operation this kind of case holds."""
        if self.is_replacement:
            return LineOperationLock.Operation.SIM_REPLACEMENT
        return LineOperationLock.Operation.SIM_TYPE_CHANGE

    @property
    def supplier_submitted(self) -> bool:
        return self.supplier_submitted_at is not None


class SimTypeChangeEvent(models.Model):
    """Append-only audit trail for a case. Rows are never edited or deleted."""

    tenant = tenant_field()
    case = models.ForeignKey(SimTypeChangeCase, on_delete=models.PROTECT, related_name="events")
    # Null for system / supplier actions.
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    actor_role = models.CharField(max_length=32, blank=True, default="")
    # status_change | physical_fulfilment | esim_fulfilment | case_opened | command_* …
    kind = models.CharField(max_length=48)
    status_before = models.CharField(max_length=32, blank=True, default="")
    status_after = models.CharField(max_length=32, blank=True, default="")
    status_source = models.CharField(max_length=16, choices=StatusSource.choices)
    version = models.PositiveIntegerField()
    # Redacted reason text only; no identifiers or secrets.
    reason = models.CharField(max_length=255, blank=True, default="")
    evidence = models.ForeignKey(
        "SupplierVerificationEvidence", on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    detail = models.JSONField(default=dict, blank=True)
    trace_id = models.CharField(max_length=64, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["created_at", "id"]

    def __str__(self):
        return f"{self.kind} {self.status_before}→{self.status_after} (v{self.version})"

    def save(self, *args, **kwargs):
        if self.pk is not None:
            raise ValueError("SIM type change events are append-only")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValueError("SIM type change events are append-only")


class StepUpGrant(models.Model):
    """Recorded identity verification for one case and one purpose (v2.1 A3).

    Phase 1: a Customer Security Support Agent performs the Security-approved
    independent check and records the outcome here. Single use, short-lived,
    bound to the exact case. No passwords, OTPs, document images or raw
    answers are stored.
    """

    class Purpose(models.TextChoices):
        SIM_TYPE_CHANGE = "sim_type_change", "SIM type change"
        SIM_REPLACEMENT = "sim_replacement", "SIM replacement (CT-004)"
        ESIM_INSTALL_ACCESS = "esim_install_access", "eSIM install access"

    class Method(models.TextChoices):
        SUPERVISED_SUPPORT = "supervised_support", "Supervised independent verification"
        INDEPENDENT_MFA = "independent_mfa", "Independent MFA (Phase 2)"

    class Assurance(models.TextChoices):
        PASSED = "passed", "Passed"
        FAILED = "failed", "Failed"
        REFERRED = "referred", "Referred to Security / Fraud"

    uuid = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    tenant = tenant_field()
    case = models.ForeignKey(SimTypeChangeCase, on_delete=models.CASCADE, related_name="step_up_grants")
    line = models.ForeignKey("add_line.Line", on_delete=models.CASCADE, related_name="step_up_grants")
    subject = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="step_up_grants")
    purpose = models.CharField(max_length=32, choices=Purpose.choices)
    verification_method = models.CharField(max_length=32, choices=Method.choices)
    assurance_result = models.CharField(max_length=16, choices=Assurance.choices)
    risk_tier = models.CharField(max_length=16, blank=True, default="")
    risk_decision_id = models.CharField(max_length=64, blank=True, default="")
    # Version of the Security-approved procedure the agent followed.
    policy_version = models.CharField(max_length=32)
    # External decision reference (call ID, ticket); no PII.
    external_reference = models.CharField(max_length=128, blank=True, default="")
    verified_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+"
    )
    # Second person; required for high-risk grants and overrides.
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    issued_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    consumed_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)
    revoke_reason = models.CharField(max_length=64, blank=True, default="")

    class Meta:
        ordering = ["-issued_at"]

    def __str__(self):
        return f"step-up {self.purpose} · case {self.case_id} · {self.assurance_result}"


class ProviderCommand(models.Model):
    """One supplier action (v2.0 §9.2, v2.1 A3).

    Phase 1 (manual Auriga): a Network Ops Authoriser approves the work item
    (`authorised_by`), then an Executor carries it out and records the
    supplier correlation (`executed_by`). Neither may be the person who
    verified the customer. A timeout after sending is UNKNOWN, never FAILED:
    reconcile first and never resend a swap blindly.
    """

    class Operation(models.TextChoices):
        SIM_CARD_SWAP = "SIM_CARD_SWAP", "SIM card swap"

    class Channel(models.TextChoices):
        MANUAL_AURIGA = "manual_auriga", "Manual (Auriga, Network Ops)"
        API = "api", "Supplier API"

    class Status(models.TextChoices):
        PENDING = "PENDING", "Authorised, not yet executed"
        SENT = "SENT", "Executed / sent"
        ACKNOWLEDGED = "ACKNOWLEDGED", "Acknowledged by supplier"
        UNKNOWN = "UNKNOWN", "Outcome unknown"
        FAILED = "FAILED", "Failed (supplier rejected)"
        CANCELLED = "CANCELLED", "Cancelled before execution"
        DEAD_LETTER = "DEAD_LETTER", "Dead letter"

    OPEN_STATUSES = (Status.PENDING, Status.SENT, Status.UNKNOWN)

    uuid = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    tenant = tenant_field()
    case = models.ForeignKey(SimTypeChangeCase, on_delete=models.PROTECT, related_name="commands")
    operation = models.CharField(max_length=16, choices=Operation.choices, default=Operation.SIM_CARD_SWAP)
    channel = models.CharField(max_length=16, choices=Channel.choices)
    idempotency_key = models.CharField(max_length=128, unique=True)
    correlation_id = models.CharField(max_length=128, blank=True, default="", db_index=True)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PENDING, db_index=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    next_attempt_at = models.DateTimeField(null=True, blank=True)
    # Hash of the supplier's response; the raw body is not kept here.
    response_digest = models.CharField(max_length=64, blank=True, default="")
    last_error = models.JSONField(null=True, blank=True)

    authorised_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    authorised_at = models.DateTimeField(null=True, blank=True)
    executed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    executed_at = models.DateTimeField(null=True, blank=True)
    ticket_reference = models.CharField(max_length=64, blank=True, default="")
    target_serial_masked = models.CharField(max_length=32, blank=True, default="")
    acknowledged_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            # One live supplier action per case.
            models.UniqueConstraint(
                fields=["case"],
                condition=Q(status__in=["PENDING", "SENT", "UNKNOWN"]),
                name="sim_change_one_open_command_per_case",
            ),
        ]

    def __str__(self):
        return f"{self.operation} · {self.channel} · {self.status}"


class SupplierVerificationEvidence(models.Model):
    """One supplier read used to judge whether the new SIM is bound (v2.1 §4.2).

    `binding_confirmed` is True only when every invariant matched: same
    subscriber and MSISDN, current serial is the reserved replacement ICCID,
    status Active, old serial no longer assigned, and plan/term unchanged.
    Identifiers are stored as fingerprints; the supplier response only as a hash.
    """

    tenant = tenant_field()
    case = models.ForeignKey(SimTypeChangeCase, on_delete=models.PROTECT, related_name="evidence")
    source = models.CharField(max_length=32)  # e.g. "subscriber_read", "auriga_manual"
    subscriber_id = models.CharField(max_length=64, blank=True, default="")
    msisdn_matches = models.BooleanField(default=False)
    subscriber_matches = models.BooleanField(default=False)
    current_serial_is_target = models.BooleanField(default=False)
    old_serial_detached = models.BooleanField(default=False)
    service_active = models.BooleanField(default=False)
    # Plan and term as we hold them; allowances, add-ons and billing cycle are
    # held by the supplier / usage platform and recorded in `checks` when read.
    commercial_terms_unchanged = models.BooleanField(default=False)
    checks = models.JSONField(default=dict, blank=True)
    supplier_status = models.CharField(max_length=32, blank=True, default="")
    target_serial_fingerprint = models.CharField(max_length=64, blank=True, default="")
    old_serial_fingerprint = models.CharField(max_length=64, blank=True, default="")
    response_sha256 = models.CharField(max_length=64, blank=True, default="")
    fetched_at = models.DateTimeField()
    recorded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-fetched_at"]
        verbose_name_plural = "supplier verification evidence"

    def __str__(self):
        return f"evidence {self.source} @ {self.fetched_at:%Y-%m-%d %H:%M} · confirmed={self.binding_confirmed}"

    @property
    def binding_confirmed(self) -> bool:
        return self.identity_confirmed and self.service_active

    @property
    def identity_confirmed(self) -> bool:
        """The swap happened to the right subscriber, number and SIM, whatever
        the new SIM's service status (a lost / stolen line stays barred)."""
        return all((
            self.msisdn_matches, self.subscriber_matches, self.current_serial_is_target,
            self.old_serial_detached, self.commercial_terms_unchanged,
        ))


class SwapSimStock(models.Model):
    """One supplier-recognised Swap SIM available for SIM type changes (v2.1 B4).

    A Swap SIM has no MSISDN; the swap binds the existing subscriber and
    number to it. Sales SIMs (pre-assigned numbers), SIMs of another tenant,
    SIMs already bound to a line and unverified records can never be reserved.

    The `Sim` row carries `inventory_purpose="swap"` so the shop never sells
    it. Reservation is confirmed by Network Ops against the supplier
    (`supplier_check_reference`) in Phase 1.
    """

    class Status(models.TextChoices):
        AVAILABLE = "AVAILABLE", "Available"
        RESERVED = "RESERVED", "Reserved for a case"
        ASSIGNED = "ASSIGNED", "Bound to a line"
        QUARANTINED = "QUARANTINED", "Quarantined (needs Ops check)"
        RETIRED = "RETIRED", "Retired"

    tenant = tenant_field()
    sim = models.OneToOneField("sims.Sim", on_delete=models.PROTECT, related_name="swap_stock")
    sim_format = models.CharField(max_length=4, choices=SimType.choices)
    # Status as reported by the supplier / stock feed, e.g. "AVAILABLE".
    supplier_status = models.CharField(max_length=32, blank=True, default="")
    supplier_pool_id = models.CharField(max_length=64, blank=True, default="")
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.AVAILABLE, db_index=True)

    reserved_case = models.ForeignKey(
        SimTypeChangeCase, on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    reservation_expires_at = models.DateTimeField(null=True, blank=True)
    reserved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    # Network Ops' confirmation that the supplier sees this SIM as an
    # unassigned Swap SIM in our pool (Auriga check / ticket reference).
    supplier_check_reference = models.CharField(max_length=128, blank=True, default="")
    quarantine_reason = models.CharField(max_length=255, blank=True, default="")

    # Provenance: where this stock record came from.
    source = models.CharField(max_length=128)
    imported_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    imported_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["imported_at", "id"]
        verbose_name = "Swap SIM stock"
        verbose_name_plural = "Swap SIM stock"
        constraints = [
            # A case holds at most one reserved Swap SIM.
            models.UniqueConstraint(
                fields=["reserved_case"], condition=Q(status="RESERVED"),
                name="sim_change_one_reserved_swap_sim_per_case",
            ),
            models.CheckConstraint(
                condition=~Q(status="RESERVED") | Q(reserved_case__isnull=False),
                name="sim_change_reserved_stock_has_case",
            ),
        ]

    def __str__(self):
        return f"swap {self.sim_format} …{self.sim.iccid[-4:]} · {self.status}"


class CourierCheck(models.Model):
    """A named staff member's check of the courier's ACTUAL tracking record
    (CT-004 Final Clarification V1.2 §5 B; applies to CT-004 and CT-005).

    Not a copy of what staff typed at dispatch: the checker reads the
    courier's own record and states what it shows. Delivery to the address
    corroborates; it doesn't prove who received the parcel. Append-only.
    """

    class Outcome(models.TextChoices):
        DELIVERED = "DELIVERED", "Courier shows delivered"
        IN_TRANSIT = "IN_TRANSIT", "Courier shows not delivered yet"
        RETURNED = "RETURNED", "Courier shows returned / failed"
        NOT_FOUND = "NOT_FOUND", "Tracking reference not found at courier"

    tenant = tenant_field()
    case = models.ForeignKey(SimTypeChangeCase, on_delete=models.PROTECT, related_name="courier_checks")
    checked_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    checked_at = models.DateTimeField(auto_now_add=True)
    # What the checker looked up at the courier; must equal the case's tracking reference.
    tracking_reference_checked = models.CharField(max_length=64)
    outcome = models.CharField(max_length=12, choices=Outcome.choices)
    # The courier's delivery postcode/area agrees with the approved delivery address.
    destination_matches = models.BooleanField()
    # Screenshot / ticket / courier proof-of-delivery reference. Required.
    evidence_reference = models.CharField(max_length=128)
    note = models.CharField(max_length=255, blank=True, default="")

    class Meta:
        ordering = ["-checked_at", "-id"]
        verbose_name = "courier tracking check"

    def __str__(self):
        return f"{self.case_id} · {self.outcome} · {self.checked_at:%Y-%m-%d %H:%M}"


class HandoverException(models.Model):
    """Two-person exception for a physical SIM handover in HOLD_REVIEW
    (CT-004 V1.2 §5 D: no one-person override).

    One Security / Fraud member requests it with a documented reason and the
    problems it covers; a DIFFERENT member approves it. It waives only the
    problems listed in `covered_codes` (courier / risk problems); anything
    new found later still blocks the swap. It never replaces the stock chain
    or the customer's own confirmation.
    """

    class Method(models.TextChoices):
        DOCUMENTED = "documented_exception", "Documented exception"
        IN_PERSON = "in_person_possession", "Controlled in-person possession check"
        ASSISTED = "assisted_possession", "Assisted possession check"

    tenant = tenant_field()
    case = models.ForeignKey(SimTypeChangeCase, on_delete=models.PROTECT, related_name="handover_exceptions")
    method = models.CharField(max_length=24, choices=Method.choices)
    reason = models.CharField(max_length=255)
    evidence_reference = models.CharField(max_length=128, blank=True, default="")
    covered_codes = models.JSONField(default=list)
    requested_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    requested_at = models.DateTimeField(auto_now_add=True)
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    approved_at = models.DateTimeField(null=True, blank=True)
    withdrawn_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-requested_at", "-id"]
        verbose_name = "handover exception (two-person)"
        constraints = [
            models.CheckConstraint(
                condition=Q(approved_by__isnull=True) | ~Q(approved_by=models.F("requested_by")),
                name="sim_change_exception_two_people",
            ),
            # At most one exception waiting for approval per case.
            models.UniqueConstraint(
                fields=["case"], condition=Q(approved_at__isnull=True, withdrawn_at__isnull=True),
                name="sim_change_one_pending_exception_per_case",
            ),
        ]

    def __str__(self):
        state = "approved" if self.approved_at else ("withdrawn" if self.withdrawn_at else "pending")
        return f"{self.case_id} · {self.get_method_display()} · {state}"

    @property
    def is_active(self) -> bool:
        return self.approved_at is not None and self.withdrawn_at is None


class SimChangePlanEligibility(models.Model):
    """Which plans may change SIM type, per direction (Addendum v2.1 B5).

    Versioned and disabled by default: a plan with no enabled, effective row
    is not eligible. Product enables plans once Commercial has approved them.
    """

    tenant = tenant_field()
    plan = models.ForeignKey("plans.Plan", on_delete=models.PROTECT, related_name="sim_change_eligibility")
    version = models.CharField(max_length=32)
    enabled = models.BooleanField(default=False)
    psim_to_esim = models.BooleanField(default=False)
    esim_to_psim = models.BooleanField(default=False)
    effective_from = models.DateTimeField()
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    approval_reference = models.CharField(max_length=128, blank=True, default="")
    notes = models.CharField(max_length=255, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["plan_id", "-effective_from"]
        verbose_name = "plan eligibility for SIM type change"
        verbose_name_plural = "plan eligibility for SIM type change"
        constraints = [
            models.UniqueConstraint(fields=["tenant", "plan", "version"], name="sim_change_plan_eligibility_version"),
        ]

    def __str__(self):
        return f"{self.plan} v{self.version} ({'on' if self.enabled else 'off'})"

    def allows(self, direction: str) -> bool:
        """Whether this plan allows a SIM TYPE CHANGE in `direction`.

        Replacements don't use this matrix (CT-004 has its own eligibility);
        any other direction is refused rather than guessed.
        """
        if not self.enabled:
            return False
        if direction == Direction.PSIM_TO_ESIM:
            return self.psim_to_esim
        if direction == Direction.ESIM_TO_PSIM:
            return self.esim_to_psim
        return False


class IdempotencyRecord(models.Model):
    """Stored outcome of a request made with an Idempotency-Key (v2.0 §8.1).

    Scoped to tenant + user + operation (+ line). A replay with the same body
    gets the stored response; a replay with a different body is rejected.
    """

    tenant = tenant_field()
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+")
    scope = models.CharField(max_length=96)
    key = models.CharField(max_length=128)
    request_digest = models.CharField(max_length=64)
    status_code = models.PositiveSmallIntegerField(null=True, blank=True)
    response = models.JSONField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["tenant", "user", "scope", "key"], name="sim_change_idempotency_key"),
        ]

    def __str__(self):
        return f"{self.scope} · {self.key}"


class LineOperationLock(models.Model):
    """At most one line-changing operation per line at a time.

    Held while a SIM type change, a plan change (and later a Task 04
    replacement / suspension) is open; released when it ends. Acquire through
    `services.line_lock`. Number transfers (PAC/STAC) don't hold this lock:
    an open `PortRequest` counts as the line being busy, and the transfer code
    refuses to start or send while a lock is held (Plan change V1.1 B2).
    """

    class Operation(models.TextChoices):
        SIM_TYPE_CHANGE = "sim_type_change", "SIM type change"
        PLAN_CHANGE = "plan_change", "Plan change"
        SIM_REPLACEMENT = "sim_replacement", "SIM replacement (Task 04)"
        SUSPENSION = "suspension", "Suspension (Task 04)"

    tenant = tenant_field()
    line = models.ForeignKey("add_line.Line", on_delete=models.PROTECT, related_name="operation_locks")
    operation = models.CharField(max_length=24, choices=Operation.choices)
    # Opaque reference to the holder, e.g. the case UUID.
    reference = models.CharField(max_length=64)
    acquired_at = models.DateTimeField(auto_now_add=True)
    released_at = models.DateTimeField(null=True, blank=True)
    release_reason = models.CharField(max_length=64, blank=True, default="")
    # When Operations was alerted that this lock looks stuck (alerted once;
    # a stuck lock is never released automatically). Plan change V1.2 §03.
    stale_alerted_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-acquired_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["line"], condition=Q(released_at__isnull=True), name="sim_change_one_lock_per_line",
            ),
        ]

    def __str__(self):
        state = "released" if self.released_at else "held"
        return f"{self.operation} lock on line {self.line_id} ({state})"


# ── Lost / stolen SIM: security incident (CT-004 v1.1 Q2, V1.2 §2–§4) ────


def _incident_reference() -> str:
    return "SEC-" + uuid.uuid4().hex[:10].upper()


class LineSecurityIncident(models.Model):
    """A lost / stolen / suspected-fraud report on one line (CT-004).

    Separate from the replacement case: the bar is protective and takes
    priority over everything else on the line (v1.1 Q2). While an incident is
    open the line is frozen: no plan change, SIM type change or number
    transfer, only a SIM replacement (`services.line_lock`).

    Bar: the report itself authorises it (customer or one agent, no second
    approver). REPORTED carries no supplier command: the bar work item
    (`IncidentCommand`) is created only when Network Ops record the manual
    Auriga bar. Only a fresh supplier read of the same SIM and subscriber
    showing the line barred makes it BARRED, with that read kept as evidence
    (`IncidentSupplierRead`). A refusal, timeout, stale or mismatched read or
    unknown outcome is BAR_UNCONFIRMED: escalate, reconcile, never retry
    blindly (Engineering Handoff §03).

    Restore: never automatic. Security records a fresh step-up, a different
    person authorises, a third person executes, and only a fresh read showing
    the line active makes it RESTORED (V1.2 §4). Billing is not touched.
    """

    class Reason(models.TextChoices):
        LOST = "lost", "Lost"
        STOLEN = "stolen", "Stolen"
        SUSPECTED_FRAUD = "suspected_fraud", "Suspected fraud / unauthorised use"

    class Channel(models.TextChoices):
        SELF_SERVICE = "self_service", "Customer (signed in)"
        ASSISTED = "assisted", "Agent-assisted"

    class Status(models.TextChoices):
        REPORTED = "REPORTED", "Reported, bar not yet sent"
        BAR_PENDING = "BAR_PENDING", "Bar sent, waiting for network confirmation"
        BAR_UNCONFIRMED = "BAR_UNCONFIRMED", "Bar not confirmed: refused, unknown or unproven (escalated)"
        BARRED = "BARRED", "Barred (network confirmed)"
        SWAPPED = "SWAPPED", "Replacement SIM bound (line still barred)"
        RESTORE_PENDING = "RESTORE_PENDING", "Restore requested"
        RESTORED = "RESTORED", "Restored (network confirmed)"
        CLOSED = "CLOSED", "Closed"

    # Statuses in which the line stays frozen.
    FREEZING_STATUSES = (
        Status.REPORTED, Status.BAR_PENDING, Status.BAR_UNCONFIRMED, Status.BARRED,
        Status.SWAPPED, Status.RESTORE_PENDING,
    )
    CLOSED_STATUSES = (Status.RESTORED, Status.CLOSED)

    class LineState(models.TextChoices):
        """What the line looked like before the bar (G5: a suspension that was
        already there must never count as our bar)."""
        ACTIVE = "active", "Active"
        SUSPENDED = "suspended", "Already suspended / barred"
        UNKNOWN = "unknown", "Not sure"

    class NewSimState(models.TextChoices):
        """The replacement SIM as the supplier showed it when the swap was
        confirmed (G10). Barred is expected; active or unknown is alerted."""
        BARRED = "barred", "Barred (expected)"
        ACTIVE = "active", "Active - check the bar"
        UNKNOWN = "unknown", "Unknown - check the bar"

    uuid = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    reference = models.CharField(max_length=16, unique=True, default=_incident_reference, editable=False)
    tenant = tenant_field()
    line = models.ForeignKey("add_line.Line", on_delete=models.PROTECT, related_name="security_incidents")
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="security_incidents")
    reported_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    report_channel = models.CharField(max_length=16, choices=Channel.choices)
    reason = models.CharField(max_length=16, choices=Reason.choices)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.REPORTED, db_index=True)
    version = models.PositiveIntegerField(default=1)
    # Anti-abuse signals at report time: IP, user agent, flags. No secrets.
    risk_signals = models.JSONField(default=dict, blank=True)
    # The SIM that was on the line when it was reported.
    reported_sim = models.ForeignKey(
        "sims.Sim", on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    replacement_case = models.ForeignKey(
        SimTypeChangeCase, on_delete=models.PROTECT, null=True, blank=True, related_name="security_incidents"
    )

    # The line before the bar: our record at report time, and what Network
    # Ops saw in Auriga just before applying the bar.
    line_status_at_report = models.CharField(max_length=24, blank=True, default="")
    status_before_bar = models.CharField(max_length=16, choices=LineState.choices, blank=True, default="")

    # Last supplier read used to judge the bar / restore (every read is kept
    # in IncidentSupplierRead; these mirror the latest one).
    supplier_status = models.CharField(max_length=32, blank=True, default="")
    supplier_correlation_id = models.CharField(max_length=128, blank=True, default="")
    supplier_read_at = models.DateTimeField(null=True, blank=True)
    # The read that proved the bar / the restore.
    bar_evidence = models.ForeignKey(
        "IncidentSupplierRead", on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    restore_evidence = models.ForeignKey(
        "IncidentSupplierRead", on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    # The replacement SIM when the swap was confirmed, and the read showing it.
    new_sim_state_after_swap = models.CharField(max_length=8, choices=NewSimState.choices, blank=True, default="")
    swap_evidence = models.ForeignKey(
        "IncidentSupplierRead", on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )

    # Restore (V1.2 §4): fresh step-up recorded by Security, then two more people.
    restore_requested_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    restore_step_up = models.JSONField(default=dict, blank=True)  # method, policy_version, reference, verified_at
    restore_from_status = models.CharField(max_length=16, blank=True, default="")

    reported_at = models.DateTimeField(auto_now_add=True)
    bar_sent_at = models.DateTimeField(null=True, blank=True)
    barred_at = models.DateTimeField(null=True, blank=True)  # network confirmation time
    swapped_at = models.DateTimeField(null=True, blank=True)
    restore_requested_at = models.DateTimeField(null=True, blank=True)
    restored_at = models.DateTimeField(null=True, blank=True)
    closed_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-reported_at"]
        verbose_name = "line security incident"
        permissions = [
            ("report_security_incident", "Can report a lost / stolen SIM for a customer and manage the bar"),
            ("execute_bar", "Can record an executed Auriga emergency bar"),
            ("request_restore", "Can request a restore after a fresh step-up"),
            ("authorise_restore", "Can authorise a restore (second person)"),
            ("execute_restore", "Can record an executed Auriga restore (third person)"),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["tenant", "line"],
                condition=~Q(status__in=["RESTORED", "CLOSED"]),
                name="sim_change_one_open_incident_per_line",
            ),
        ]

    def __str__(self):
        return f"{self.reference} · {self.get_reason_display()} · {self.status}"

    @property
    def freezes_line(self) -> bool:
        return self.status in self.FREEZING_STATUSES


class LineSecurityIncidentEvent(models.Model):
    """Append-only audit trail for a security incident."""

    tenant = tenant_field()
    incident = models.ForeignKey(LineSecurityIncident, on_delete=models.PROTECT, related_name="events")
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    kind = models.CharField(max_length=48)
    status_before = models.CharField(max_length=16, blank=True, default="")
    status_after = models.CharField(max_length=16, blank=True, default="")
    version = models.PositiveIntegerField()
    reason = models.CharField(max_length=255, blank=True, default="")
    detail = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["created_at", "id"]

    def __str__(self):
        return f"{self.kind} {self.status_before}→{self.status_after} (v{self.version})"

    def save(self, *args, **kwargs):
        if self.pk is not None:
            raise ValueError("Security incident events are append-only")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValueError("Security incident events are append-only")


class IncidentCommand(models.Model):
    """One supplier action for a security incident: bar or restore (V1.2 §4).

    Kept apart from the swap `ProviderCommand` on purpose: the three supplier
    purposes (bar, swap, restore) are separate work items with separate rules.
    Phase 1 is manual Auriga by Network Ops; no API writes. A timeout is
    UNKNOWN, never FAILED: reconcile, never resend blindly.
    """

    class Operation(models.TextChoices):
        SECURITY_BAR = "SECURITY_BAR", "Emergency bar"
        SECURITY_RESTORE = "SECURITY_RESTORE", "Restore after bar"

    class Status(models.TextChoices):
        PENDING = "PENDING", "Authorised, not yet executed"
        SENT = "SENT", "Executed in Auriga"
        ACKNOWLEDGED = "ACKNOWLEDGED", "Confirmed by a supplier read"
        UNKNOWN = "UNKNOWN", "Outcome unknown"
        FAILED = "FAILED", "Rejected by the network"
        CANCELLED = "CANCELLED", "Cancelled before execution"

    OPEN_STATUSES = (Status.PENDING, Status.SENT, Status.UNKNOWN)

    uuid = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    tenant = tenant_field()
    incident = models.ForeignKey(LineSecurityIncident, on_delete=models.PROTECT, related_name="commands")
    operation = models.CharField(max_length=20, choices=Operation.choices)
    channel = models.CharField(max_length=16, choices=ProviderCommand.Channel.choices,
                               default=ProviderCommand.Channel.MANUAL_AURIGA)
    idempotency_key = models.CharField(max_length=128, unique=True)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PENDING, db_index=True)
    correlation_id = models.CharField(max_length=128, blank=True, default="")
    ticket_reference = models.CharField(max_length=64, blank=True, default="")
    last_error = models.JSONField(null=True, blank=True)
    authorised_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="+")
    authorised_at = models.DateTimeField(auto_now_add=True)
    executed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True, related_name="+"
    )
    executed_at = models.DateTimeField(null=True, blank=True)
    acknowledged_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["incident"],
                condition=Q(status__in=["PENDING", "SENT", "UNKNOWN"]),
                name="sim_change_one_open_command_per_incident",
            ),
        ]

    def __str__(self):
        return f"{self.operation} · {self.status}"


class IncidentSupplierRead(models.Model):
    """One supplier read taken to judge a bar or a restore (Handoff §03).

    Every read is kept, accepted or not, so the evidence behind BARRED /
    RESTORED can always be shown: which SIM and subscriber were read, what the
    supplier said, when, and why it was or wasn't enough. No full SIM
    identifiers or raw responses: the response is kept only as a hash.
    Append-only.
    """

    class Purpose(models.TextChoices):
        BAR = "bar", "Bar"
        SWAP = "swap", "Swap (new SIM state)"
        RESTORE = "restore", "Restore"

    uuid = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    tenant = tenant_field()
    incident = models.ForeignKey(LineSecurityIncident, on_delete=models.PROTECT, related_name="reads")
    purpose = models.CharField(max_length=8, choices=Purpose.choices)
    read_ok = models.BooleanField(default=False)
    supplier_status = models.CharField(max_length=32, blank=True, default="")
    correlation_id = models.CharField(max_length=128, blank=True, default="")
    read_at = models.DateTimeField(null=True, blank=True)
    sim_matches = models.BooleanField(default=False)
    msisdn_matches = models.BooleanField(default=False)
    subscriber_matches = models.BooleanField(default=False)
    # "subscriber_id" when we hold the supplier subscriber ID, else "msisdn".
    subscriber_basis = models.CharField(max_length=16, blank=True, default="")
    response_sha256 = models.CharField(max_length=64, blank=True, default="")
    accepted = models.BooleanField(default=False)
    # Why it wasn't enough (codes), empty when accepted.
    problems = models.JSONField(default=list, blank=True)
    recorded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        verbose_name = "incident supplier read"

    def __str__(self):
        return f"{self.reference} · {self.purpose} · {'accepted' if self.accepted else 'not accepted'}"

    @property
    def reference(self) -> str:
        return "RD-" + self.uuid.hex[:10].upper()

    def save(self, *args, **kwargs):
        if self.pk is not None:
            raise ValueError("Incident supplier reads are append-only")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValueError("Incident supplier reads are append-only")
