"""Admin for Change or upgrade plan.

* Plan change policies: Product/Legal build the matrix as a draft, record
  the approval evidence, then publish (same workflow as Switch & Save
  contract content). Published versions are read-only.
* Plan change requests: the Operations / Finance queue. Type the evidence
  (or reason, in the ops note) on the request first, save, then use an action:
    - Operations: confirm network, network failed, move to review, resume,
      cancel (before the cut-off), mark failed.
    - Finance: approve / reject the billing check.
  Every action is recorded in the change's event history.
"""

from django.contrib import admin, messages

from apps.switch.admin import _ApprovalAdmin, _DraftOnlyInline

from .models import (
    PlanChangeConsent, PlanChangeEvent, PlanChangePolicy, PlanChangeQuote, PlanChangeRequest, PlanChangeRule,
    PlanChangeSupplierCommand,
)
from .services import transitions
from .services.gate import PlanChangeError


class PlanChangeRuleInline(_DraftOnlyInline, admin.TabularInline):
    model = PlanChangeRule
    extra = 0
    raw_id_fields = ("from_plan", "to_plan")


@admin.register(PlanChangePolicy)
class PlanChangePolicyAdmin(_ApprovalAdmin):
    list_display = ("version", "state", "effective_from", "effective_to", "approval_reference")
    list_filter = ("state",)
    inlines = [PlanChangeRuleInline]
    fieldsets = (
        ("Version and approved wording", {"fields": ("version", "policy_text", "new_contract_message")}),
        _ApprovalAdmin.EVIDENCE_FIELDSET,
        _ApprovalAdmin.LIFECYCLE_FIELDSET,
    )


class _ReadOnlyAdmin(admin.ModelAdmin):
    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(PlanChangeQuote)
class PlanChangeQuoteAdmin(_ReadOnlyAdmin):
    list_display = ("reference", "line", "to_plan", "to_term", "proposed_amount", "effective_date",
                    "self_service_allowed", "block_code", "dry_run", "expires_at", "used_at")
    list_filter = ("dry_run", "self_service_allowed", "block_code")
    search_fields = ("reference", "line__current_msisdn", "owner__email")


class EventInline(admin.TabularInline):
    model = PlanChangeEvent
    extra = 0
    can_delete = False
    fields = ("created_at", "kind", "status_before", "status_after", "actor", "actor_role", "detail")
    readonly_fields = fields

    def has_add_permission(self, request, obj=None):
        return False


class CommandInline(admin.TabularInline):
    model = PlanChangeSupplierCommand
    extra = 0
    can_delete = False
    fields = ("channel", "status", "idempotency_key", "correlation_id", "attempts", "created_at")
    readonly_fields = fields

    def has_add_permission(self, request, obj=None):
        return False


@admin.register(PlanChangeRequest)
class PlanChangeRequestAdmin(admin.ModelAdmin):
    list_display = ("reference", "status", "supplier_state", "billing_state", "effective_date", "cancel_cutoff_at",
                    "line", "dry_run", "created_at")
    list_filter = ("status", "supplier_state", "billing_state", "dry_run")
    search_fields = ("reference", "line__current_msisdn", "owner__email")
    inlines = [CommandInline, EventInline]
    EDITABLE = ("network_evidence", "billing_evidence", "ops_note")
    actions = ("confirm_network", "network_failed", "approve_billing", "reject_billing",
               "to_manual_review", "resume", "cancel_change", "mark_failed")

    def get_readonly_fields(self, request, obj=None):
        return [f.name for f in self.model._meta.fields if f.name not in self.EDITABLE]

    def has_add_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def get_actions(self, request):
        actions = super().get_actions(request)
        actions.pop("delete_selected", None)
        return actions

    def _run(self, request, queryset, fn, done):
        ok = 0
        for change in queryset:
            try:
                fn(change)
                ok += 1
            except PlanChangeError as exc:
                self.message_user(request, f"{change.reference}: {exc.message}", messages.ERROR)
        if ok:
            self.message_user(request, f"{ok} change(s) {done}.", messages.SUCCESS)

    def _last_note(self, change):
        return (change.ops_note or "").strip().splitlines()[-1] if (change.ops_note or "").strip() else ""

    @admin.action(description="Operations: confirm network change (network evidence required)")
    def confirm_network(self, request, queryset):
        self._run(request, queryset, lambda c: transitions.confirm_network(
            c, actor=request.user, evidence=c.network_evidence), "confirmed on the network")

    @admin.action(description="Operations: network change failed (reason = last line of ops note)")
    def network_failed(self, request, queryset):
        self._run(request, queryset, lambda c: transitions.network_failed(
            c, actor=request.user, reason=self._last_note(c)), "moved to review")

    @admin.action(description="Finance: approve billing check (billing evidence required)")
    def approve_billing(self, request, queryset):
        self._run(request, queryset, lambda c: transitions.approve_billing(
            c, actor=request.user, evidence=c.billing_evidence), "billing approved")

    @admin.action(description="Finance: reject billing check (reason = last line of ops note)")
    def reject_billing(self, request, queryset):
        self._run(request, queryset, lambda c: transitions.reject_billing(
            c, actor=request.user, reason=self._last_note(c)), "moved to review")

    @admin.action(description="Operations: move to manual review")
    def to_manual_review(self, request, queryset):
        self._run(request, queryset, lambda c: transitions.to_manual_review(
            c, actor=request.user, reason=self._last_note(c)), "moved to review")

    @admin.action(description="Operations: resume from review")
    def resume(self, request, queryset):
        self._run(request, queryset, lambda c: transitions.resume(c, actor=request.user), "resumed")

    @admin.action(description="Operations: cancel (only before the cut-off)")
    def cancel_change(self, request, queryset):
        self._run(request, queryset, lambda c: transitions.cancel(
            c, actor=request.user, by_customer=False, reason=self._last_note(c)), "cancelled")

    @admin.action(description="Operations: mark failed, plan unchanged (reason = last line of ops note)")
    def mark_failed(self, request, queryset):
        self._run(request, queryset, lambda c: transitions.mark_failed(
            c, actor=request.user, reason=self._last_note(c)), "marked failed")


@admin.register(PlanChangeConsent)
class PlanChangeConsentAdmin(_ReadOnlyAdmin):
    list_display = ("request", "consent_version", "accepted_at")
