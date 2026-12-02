"""Finance screens for the line commercial ledger (Change plan V1.1 B1).

* "Ledger: Finance entry" staff add a draft, fill in what the evidence
  shows, then use "Submit for review".
* "Ledger: Finance reviewer" staff use "Approve" or "Reject" (write the
  reason in Review note first). Nobody can review a record they entered.
* Submitted records are read-only and can't be deleted. To correct a
  verified record, add a new draft for the same line.
"""

from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied

from . import services
from .models import LineCommercialRecord as Record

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
    fieldsets = (
        ("Line and evidence", {"fields": (
            "line", "source", "source_reference", "evidence_reference", "evidence_note")}),
        ("Plan and price (leave anything you can't prove empty)", {"fields": (
            "plan", "plan_sku", "term", "billing_period", "currency", "recurring_price", "list_price",
            "vat_rate_percent", "prices_include_vat")}),
        ("Discount", {"fields": (
            "discount_kind", "discount_scope", "discount_amount", "discount_reference", "discount_ends_on")}),
        ("Dates", {"fields": ("contract_start", "contract_end", "next_renewal_date", "effective_from")}),
        ("Review", {"fields": (
            "uuid", "version", "state", "entered_by", "entered_at", "submitted_at",
            "reviewed_by", "reviewed_at", "review_note", "superseded_by", "updated_at")}),
    )

    def get_readonly_fields(self, request, obj=None):
        if obj is None:
            return WORKFLOW_FIELDS + ("review_note",)
        if obj.state == Record.State.DRAFT:
            return WORKFLOW_FIELDS + ("line", "review_note")
        readonly = WORKFLOW_FIELDS + EDITABLE_COMMERCIAL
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
