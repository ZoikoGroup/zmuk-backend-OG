"""Per-line commercial ledger (Change plan CTO decision v1.0 A5, Addendum V1.1 B1).

What a customer actually pays for one line, kept apart from the line's
supplier and service state (V1.1 §01, "Data integrity"):

* One `LineCommercialRecord` per version, append-only. A correction is a new
  version; the old one becomes SUPERSEDED. Once a record leaves DRAFT its
  commercial fields can never change, and it can't be deleted.
* Every value is nullable and blank means UNKNOWN. Nothing is filled from
  catalogue defaults: no list price standing in for a payable price, no
  guessed renewal date, never £0 for "don't know".
* Only VERIFIED records are used for quotes. A record becomes verified in
  one of two ways:
    - a Finance entry, submitted with its evidence and approved by a second
      person (four-eyes: the reviewer is never the person who entered it), or
    - an automatic snapshot of a paid order this backend priced itself
      (Add a New Number / Switch & Save), carrying the order reference and
      quote hash as evidence. Only the facts that order proves are filled.
* At most one VERIFIED record per line at a time.

Per-attribute verification (CTO Addendum V1.2, decision 5.2). The record's
state says which version is in use; whether each PART of it can be trusted
is tracked separately in `attribute_evidence`, one entry per part (see
PARTS): {"status": verified | unverified, "source": EvidenceSource,
"reference": "...", "values": {field: value-as-text}}. A part with no entry
is UNKNOWN. `values` pins the evidence to the exact values it proves, so
editing a value without new evidence makes that part unverified. Only
verified parts are used for quotes or shown to customers.
"""

import uuid

from django.conf import settings
from django.db import models
from django.db.models import Q

from apps.add_line.models import Term


class ImmutableRecord(Exception):
    """A submitted, verified, rejected or superseded record was changed."""


# The parts of a record that are verified separately, and their fields.
# The first field(s) listed under REQUIRED_VALUES must be present for the
# part to be verified at all.
PARTS = {
    "price": ("plan_id", "plan_sku", "recurring_price", "list_price"),
    "discount": ("discount_kind", "discount_scope", "discount_amount", "discount_reference", "discount_ends_on"),
    "vat": ("vat_rate_percent", "prices_include_vat"),
    "term": ("term", "billing_period"),
    "contract_dates": ("contract_start", "contract_end"),
    "renewal_date": ("next_renewal_date",),
    "start_date": ("effective_from",),
}
REQUIRED_VALUES = {
    "price": ("recurring_price",),
    "discount": ("discount_kind",),
    "vat": ("vat_rate_percent", "prices_include_vat"),
    "term": ("term", "billing_period"),
    "contract_dates": ("contract_start", "contract_end"),
    "renewal_date": ("next_renewal_date",),
    "start_date": ("effective_from",),
}
PART_LABELS = {
    "price": "Price", "discount": "Discount", "vat": "VAT", "term": "Term and billing period",
    "contract_dates": "Contract dates", "renewal_date": "Next renewal date", "start_date": "Start date",
}


class EvidenceSource(models.TextChoices):
    """Where the proof for one part of a record comes from."""

    PAID_ORDER = "paid_order", "Paid order priced by this backend"
    PLAN_DATA = "plan_data", "Approved plan / discount programme data"
    VAT_POLICY = "vat_policy", "Company VAT policy (UK consumer prices include VAT)"
    CONTRACT_RECORD = "contract_record", "Contract record"
    SUPPLIER_READBACK = "supplier_readback", "Transatel read-back (line confirmed live)"
    FINANCE_ENTRY = "finance_entry", "Finance entry (four-eyes)"
    PLAN_CHANGE = "plan_change", "Effective plan change (network + Finance billing approval)"


# Sources an AUTOMATIC record may use to verify each part (V1.2 5.2). The
# renewal date is never verified automatically: only a Finance entry, which
# needs a second person, can verify it.
AUTOMATIC_PROOF = {
    "price": {EvidenceSource.PAID_ORDER, EvidenceSource.PLAN_CHANGE},
    "discount": {EvidenceSource.PAID_ORDER, EvidenceSource.PLAN_DATA, EvidenceSource.PLAN_CHANGE},
    "vat": {EvidenceSource.PAID_ORDER, EvidenceSource.VAT_POLICY, EvidenceSource.PLAN_CHANGE},
    "term": {EvidenceSource.PAID_ORDER, EvidenceSource.PLAN_CHANGE},
    "contract_dates": {EvidenceSource.CONTRACT_RECORD, EvidenceSource.PLAN_CHANGE},
    "renewal_date": set(),
    "start_date": {EvidenceSource.SUPPLIER_READBACK, EvidenceSource.PLAN_CHANGE},
}


class LineCommercialRecord(models.Model):
    class State(models.TextChoices):
        DRAFT = "draft", "Draft (being entered)"
        PENDING_REVIEW = "pending_review", "Waiting for second-person review"
        VERIFIED = "verified", "Verified (in use)"
        REJECTED = "rejected", "Rejected"
        SUPERSEDED = "superseded", "Superseded by a newer version"

    class Source(models.TextChoices):
        ADD_LINE_ORDER = "add_line_order", "Paid Add a New Number order (automatic)"
        MAIN_CHECKOUT = "main_checkout", "Paid website checkout order (automatic)"
        FINANCE_ENTRY = "finance_entry", "Finance entry (four-eyes)"
        PLAN_CHANGE = "plan_change", "Effective plan change (Finance billing approval)"
        ACTIVATION = "activation", "Line confirmed live by Transatel (automatic)"

    class BillingPeriod(models.TextChoices):
        THIRTY_DAYS = "30_days", "Every 30 days"
        MONTH = "month", "Every calendar month"

    class DiscountKind(models.TextChoices):
        NONE = "none", "No discount"
        COUPON = "coupon", "Promo code"
        PUBLIC_SECTOR = "public_sector", "Public sector"
        STUDENT = "student", "Student"
        PROMOTION = "promotion", "Promotion"
        OTHER = "other", "Other (explain in the evidence note)"

    class DiscountScope(models.TextChoices):
        FIRST_PAYMENT = "first_payment", "First payment only"
        RECURRING = "recurring", "Every payment (included in the recurring price)"

    # Automatic sources: one record per (line, order / change), so they are idempotent.
    AUTOMATIC_SOURCES = (Source.ADD_LINE_ORDER, Source.MAIN_CHECKOUT, Source.PLAN_CHANGE, Source.ACTIVATION)

    # The commercial facts. Frozen once the record leaves DRAFT.
    COMMERCIAL_FIELDS = (
        "line_id", "source", "source_reference", "evidence_reference", "evidence_note",
        "plan_id", "plan_sku", "term", "billing_period", "currency",
        "recurring_price", "list_price",
        "discount_kind", "discount_scope", "discount_amount", "discount_reference", "discount_ends_on",
        "vat_rate_percent", "prices_include_vat",
        "contract_start", "contract_end", "next_renewal_date", "effective_from",
        "attribute_evidence",
    )

    uuid = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    line = models.ForeignKey("add_line.Line", on_delete=models.PROTECT, related_name="commercial_records")
    version = models.PositiveIntegerField(editable=False)
    state = models.CharField(max_length=16, choices=State.choices, default=State.DRAFT, db_index=True)

    # ── Provenance ──
    source = models.CharField(max_length=16, choices=Source.choices, default=Source.FINANCE_ENTRY)
    source_reference = models.CharField(
        max_length=64, blank=True, default="",
        help_text="Order reference for automatic records; ticket or case reference for Finance entries.")
    evidence_reference = models.CharField(
        max_length=255, blank=True, default="",
        help_text="Where the evidence is: invoice, contract, payment or Finance record IDs.")
    evidence_note = models.TextField(blank=True, default="", help_text="What the evidence shows and how it was checked.")

    # ── Commercial facts (blank / empty = unknown) ──
    plan = models.ForeignKey("plans.Plan", on_delete=models.PROTECT, null=True, blank=True, related_name="+")
    plan_sku = models.CharField(max_length=64, blank=True, default="")
    term = models.CharField(max_length=3, choices=Term.choices, blank=True, default="")
    billing_period = models.CharField(max_length=8, choices=BillingPeriod.choices, blank=True, default="")
    currency = models.CharField(max_length=3, default="GBP")
    recurring_price = models.DecimalField(
        max_digits=8, decimal_places=2, null=True, blank=True,
        help_text="What the customer pays each billing period, in £, after any recurring discount.")
    list_price = models.DecimalField(
        max_digits=8, decimal_places=2, null=True, blank=True,
        help_text="The plan's catalogue price when this applied, for reference only. Never used as the payable price.")
    discount_kind = models.CharField(max_length=16, choices=DiscountKind.choices, blank=True, default="")
    discount_scope = models.CharField(max_length=16, choices=DiscountScope.choices, blank=True, default="")
    discount_amount = models.DecimalField(max_digits=8, decimal_places=2, null=True, blank=True)
    discount_reference = models.CharField(max_length=64, blank=True, default="", help_text="e.g. the promo code.")
    discount_ends_on = models.DateField(null=True, blank=True)
    vat_rate_percent = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    prices_include_vat = models.BooleanField(null=True, blank=True)
    contract_start = models.DateField(null=True, blank=True, help_text="Start of the minimum term, if any.")
    contract_end = models.DateField(null=True, blank=True, help_text="Last day of the minimum term, if any.")
    next_renewal_date = models.DateField(
        null=True, blank=True, help_text="Next verified billing / renewal date. Leave empty if not verified.")
    effective_from = models.DateField(null=True, blank=True, help_text="Date these terms started to apply.")

    # Per-part proof (see the module docstring and PARTS). Frozen with the
    # commercial fields once the record leaves DRAFT.
    attribute_evidence = models.JSONField(default=dict, blank=True)

    # ── Four-eyes workflow ──
    entered_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True, related_name="+",
        help_text="Empty for automatic records.")
    entered_at = models.DateTimeField(auto_now_add=True)
    submitted_at = models.DateTimeField(null=True, blank=True)
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True, related_name="+")
    reviewed_at = models.DateTimeField(null=True, blank=True)
    review_note = models.TextField(blank=True, default="")
    superseded_by = models.ForeignKey(
        "self", on_delete=models.PROTECT, null=True, blank=True, related_name="supersedes")
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["line_id", "-version"]
        verbose_name = "line commercial record"
        constraints = [
            models.UniqueConstraint(fields=["line", "version"], name="line_ledger_one_row_per_version"),
            models.UniqueConstraint(
                fields=["line"], condition=Q(state="verified"), name="line_ledger_one_verified_per_line",
            ),
            models.UniqueConstraint(
                fields=["line", "source", "source_reference"],
                condition=Q(source__in=["add_line_order", "main_checkout", "plan_change", "activation"]),
                name="line_ledger_one_record_per_order",
            ),
        ]
        permissions = [
            ("enter_commercial_record", "Can enter and submit line commercial records (Finance)"),
            ("review_commercial_record", "Can approve or reject line commercial records (Finance reviewer)"),
        ]

    def __str__(self):
        return f"{self.line} · v{self.version} · {self.get_state_display()}"

    def save(self, *args, **kwargs):
        if self.pk:
            stored = type(self).objects.filter(pk=self.pk).values("state", *self.COMMERCIAL_FIELDS).first()
            if stored and stored["state"] != self.State.DRAFT:
                changed = [f for f in self.COMMERCIAL_FIELDS if stored[f] != getattr(self, f)]
                if changed:
                    raise ImmutableRecord(
                        f"Record v{self.version} is {stored['state']}; its commercial fields can't change "
                        f"({', '.join(changed)}). Enter a new version instead.")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        if self.state != self.State.DRAFT:
            raise ImmutableRecord("Only a draft can be deleted; the ledger keeps every submitted version.")
        return super().delete(*args, **kwargs)
