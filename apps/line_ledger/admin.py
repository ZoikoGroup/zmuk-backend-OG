"""Finance screens for the line commercial ledger (Change plan V1.1 B1, V1.2 5.2).

* "Ledger: Finance entry" staff add a draft, fill in what the evidence
  shows, and give the evidence reference for EACH part they can prove
  (price, discount, VAT, term, contract dates, renewal date, start date).
  A part without its own evidence reference stays unverified. Then use
  "Submit for review".
* "Ledger: Finance reviewer" staff use "Approve" or "Reject" (write the
  reason in Review note first). Nobody can review a record they entered.
* Submitted records are read-only and can't be deleted. To correct a
  verified record, add a new draft for the same line.
"""

from django import forms
from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied
from django.utils.html import format_html, format_html_join

from . import services
from .models import PART_LABELS, PARTS
from .models import LineCommercialRecord as Record


def _evidence_field(part):
    return f"evidence_{part}"


class _RecordFormBase(forms.ModelForm):
    class Meta:
        model = Record
        exclude = ("attribute_evidence",)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        evidence = (self.instance.attribute_evidence or {}) if self.instance and self.instance.pk else {}
        for part in PARTS:
            field = self.fields.get(_evidence_field(part))
            entry = evidence.get(part) or {}
            if field is None:
                continue
            if entry.get("source") == "finance_entry":
                field.initial = entry.get("reference", "")
            if entry.get("status") == "verified" and entry.get("source") != "finance_entry":
                field.help_text += f" Currently proven by: {entry.get('source')} ({entry.get('reference')})."

    def evidence_references(self) -> dict:
        return {part: self.cleaned_data.get(_evidence_field(part), "") for part in PARTS}


# One "evidence reference" box per part, declared on the class so the admin
# can place each next to its fields.
RecordForm = type("RecordForm", (_RecordFormBase,), {
    _evidence_field(part): forms.CharField(
        label=f"Evidence for: {PART_LABELS[part]}", max_length=255, required=False,
        help_text=("Invoice, contract or billing record that proves this part. Leave empty if you can't prove it: "
                   "the part then stays unverified."))
    for part in PARTS
})

WORKFLOW_FIELDS = (
    "uuid", "version", "state", "source", "entered_by", "entered_at", "submitted_at",
    "reviewed_by", "reviewed_at", "superseded_by", "updated_at",
)
EDITABLE_COMMERCIAL = (
    "line", "source_reference", "evidence_reference", "evidence_note",
    "plan", "plan_sku", "term", "billing_period", "currency", "recurring_price", "list_price",
    "discount_kind", "discount_scope", "discount_amount", "discount_reference", "discount_ends_on",
    "vat_rate_percent", "prices_include_vat",
    "contract_start", "contract_end", "next_renewal_date", "effective_from",
)


@admin.register(Record)
class LineCommercialRecordAdmin(admin.ModelAdmin):
    form = RecordForm
    list_display = (
        "line", "version", "state", "source", "term", "recurring_price", "next_renewal_date",
        "entered_by", "reviewed_by", "entered_at",
    )
    list_filter = ("state", "source", "term")
    search_fields = (
        "line__current_msisdn", "line__owner__email", "source_reference", "evidence_reference",
    )
    raw_id_fields = ("line", "plan")
    actions = ("submit_for_review", "approve_records", "reject_records")
    EDIT_FIELDSETS = (
        ("Line and evidence", {"fields": (
            "line", "source", "source_reference", "evidence_reference", "evidence_note")}),
        ("Price (leave anything you can't prove empty)", {"fields": (
            "plan", "plan_sku", "currency", "recurring_price", "list_price", "evidence_price")}),
        ("Term", {"fields": ("term", "billing_period", "evidence_term")}),
        ("VAT", {"fields": ("vat_rate_percent", "prices_include_vat", "evidence_vat")}),
        ("Discount", {"fields": (
            "discount_kind", "discount_scope", "discount_amount", "discount_reference", "discount_ends_on",
            "evidence_discount")}),
        ("Contract dates", {"fields": ("contract_start", "contract_end", "evidence_contract_dates")}),
        ("Renewal date", {"fields": ("next_renewal_date", "evidence_renewal_date")}),
        ("Start date", {"fields": ("effective_from", "evidence_start_date")}),
        ("Proof by part", {"fields": ("evidence_summary",)}),
        ("Review", {"fields": (
            "uuid", "version", "state", "entered_by", "entered_at", "submitted_at",
            "reviewed_by", "reviewed_at", "review_note", "superseded_by", "updated_at")}),
    )

    def get_fieldsets(self, request, obj=None):
        if obj is None or obj.state == Record.State.DRAFT:
            return self.EDIT_FIELDSETS
        # Submitted records are read-only: no evidence boxes, just the proof table.
        return tuple(
            (title, {"fields": tuple(f for f in opts["fields"] if not f.startswith("evidence_")
                                     or f == "evidence_summary"
                                     or f in ("evidence_reference", "evidence_note"))})
            for title, opts in self.EDIT_FIELDSETS)

    @admin.display(description="Proof by part")
    def evidence_summary(self, obj):
        if obj is None or obj.pk is None:
            return "-"
        rows = []
        for part in PARTS:
            entry = (obj.attribute_evidence or {}).get(part) or {}
            rows.append((PART_LABELS[part], services.part_status(obj, part),
                         entry.get("source") or "-", entry.get("reference") or "-"))
        return format_html(
            "<table><tr><th>Part</th><th>Status</th><th>Proof</th><th>Reference</th></tr>{}</table>",
            format_html_join("", "<tr><td>{}</td><td>{}</td><td>{}</td><td>{}</td></tr>", rows))

    def get_readonly_fields(self, request, obj=None):
        if obj is None:
            return WORKFLOW_FIELDS + ("review_note", "evidence_summary")
        if obj.state == Record.State.DRAFT:
            return WORKFLOW_FIELDS + ("line", "review_note", "evidence_summary")
        readonly = WORKFLOW_FIELDS + EDITABLE_COMMERCIAL + ("evidence_summary",)
        # A reviewer writes the reason before approving or rejecting.
        if not (obj.state == Record.State.PENDING_REVIEW and request.user.has_perm(services.REVIEW_PERM)):
            readonly += ("review_note",)
        return readonly

    def has_add_permission(self, request):
        return request.user.has_perm(services.ENTER_PERM) and super().has_add_permission(request)

    def has_change_permission(self, request, obj=None):
        if not super().has_change_permission(request, obj):
            return False
        if obj is not None and obj.state == Record.State.DRAFT:
            return obj.entered_by_id == request.user.pk  # only the author edits a draft
        return True

    def has_delete_permission(self, request, obj=None):
        if obj is None:
            return super().has_delete_permission(request)
        return (obj.state == Record.State.DRAFT and obj.entered_by_id == request.user.pk
                and super().has_delete_permission(request, obj))

    def get_actions(self, request):
        # Bulk delete would bypass the "drafts only" rule.
        actions = super().get_actions(request)
        actions.pop("delete_selected", None)
        return actions

    def save_model(self, request, obj, form, change):
        if not change:
            try:
                services.prepare_new(obj, entered_by=request.user)
            except services.LedgerError as exc:
                raise PermissionDenied(exc.message)
        if obj.state == Record.State.DRAFT and hasattr(form, "evidence_references"):
            services.set_finance_evidence(obj, form.evidence_references())
        super().save_model(request, obj, form, change)

    def _run(self, request, queryset, fn, done):
        ok = 0
        for record in queryset:
            try:
                fn(record)
                ok += 1
            except services.LedgerError as exc:
                self.message_user(request, f"{record}: {exc.message}", messages.ERROR)
        if ok:
            self.message_user(request, f"{ok} record(s) {done}.", messages.SUCCESS)

    @admin.action(description="Submit for review (records you entered)")
    def submit_for_review(self, request, queryset):
        self._run(request, queryset, lambda r: services.submit(r, by=request.user), "submitted for review")

    @admin.action(description="Approve (second person)")
    def approve_records(self, request, queryset):
        self._run(request, queryset, lambda r: services.approve(r, reviewer=request.user, note=r.review_note),
                  "approved")

    @admin.action(description="Reject (write the reason in Review note first)")
    def reject_records(self, request, queryset):
        self._run(request, queryset, lambda r: services.reject(r, reviewer=request.user, note=r.review_note),
                  "rejected")
