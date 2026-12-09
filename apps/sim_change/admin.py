"""Admin for Change SIM type: read-only records plus the staff work queue.

Rows are never edited directly. Staff steps (verification, approval, stock,
dispatch, authorise, execute, holds) are buttons on a case that open a short
form and call `services.operations`, which checks the person's role and the
separation-of-duties rules. Nothing here can confirm a swap: only a supplier
read can.
"""

from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied
from django.shortcuts import get_object_or_404, redirect
from django.template.response import TemplateResponse
from django.urls import path, reverse

from . import admin_actions
from .models import (
    CourierCheck, HandoverException, IncidentCommand, IncidentSupplierRead, LineOperationLock, LineSecurityIncident,
    LineSecurityIncidentEvent, ProviderCommand, SimChangePlanEligibility, SimTypeChangeCase, SimTypeChangeEvent,
    StatusSource, StepUpGrant, SupplierVerificationEvidence, SwapSimStock,
)
from .services import address, incidents, operations, receipt, replacement
from .services.transitions import TransitionError


class ReadOnlyAdmin(admin.ModelAdmin):
    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class EventInline(admin.TabularInline):
    model = SimTypeChangeEvent
    fields = ("created_at", "kind", "status_before", "status_after", "status_source", "actor", "reason")
    readonly_fields = fields
    extra = 0
    can_delete = False
    ordering = ("created_at", "id")

    def has_add_permission(self, request, obj=None):
        return False


class WorkQueueFilter(admin.SimpleListFilter):
    title = "work queue"
    parameter_name = "queue"
    SKIP = ("cancel", "delivery_exception")

    def lookups(self, request, model_admin):
        return [(key, a.label) for key, a in admin_actions.BY_KEY.items() if key not in self.SKIP]

    def queryset(self, request, queryset):
        action = admin_actions.BY_KEY.get(self.value())
        if action is None:
            return queryset
        open_cases = queryset.exclude(status__in=SimTypeChangeCase.TERMINAL_STATUSES)
        return queryset.filter(pk__in=[c.pk for c in open_cases if action.available(c)])


@admin.register(SimTypeChangeCase)
class SimTypeChangeCaseAdmin(ReadOnlyAdmin):
    list_display = (
        "uuid", "owner", "case_kind", "direction", "status", "physical_fulfilment", "esim_fulfilment",
        "action_owner", "risk", "version", "created_at",
    )
    list_filter = (WorkQueueFilter, "case_kind", "replacement_reason", "status", "direction", "action_owner",
                   "physical_fulfilment", "esim_fulfilment")
    search_fields = ("uuid", "owner__email", "owner__username")
    # Encrypted values and fingerprints are not shown.
    exclude = ("delivery_snapshot_encrypted", "delivery_address_fingerprint")
    inlines = [EventInline]
    change_form_template = "admin/sim_change/simtypechangecase/change_form.html"

    readonly_fields = ("handover_check",)

    @admin.display(description="Risk")
    def risk(self, obj):
        return operations.case_risk_tier(obj)

    @admin.display(description="Physical SIM handover check (A–D)")
    def handover_check(self, obj):
        if obj is None or not receipt.applies(obj):
            return "Not applicable (no physical SIM is sent)."
        result = receipt.evaluate(obj)
        if result.passed:
            waived = f" Waived by two-person exception: {', '.join(result.waived)}." if result.waived else ""
            return "Passed: the swap may be authorised." + waived
        return " ".join(result.staff_summary())

    change_list_template = "admin/sim_change/simtypechangecase/change_list.html"

    def get_urls(self):
        custom = [
            path("replacement/new/", self.admin_site.admin_view(self.assisted_replacement_view),
                 name="sim_change_assisted_replacement"),
            path("<uuid:case_id>/action/<str:action>/", self.admin_site.admin_view(self.action_view),
                 name="sim_change_case_action"),
        ]
        return custom + super().get_urls()

    def changelist_view(self, request, extra_context=None):
        extra_context = extra_context or {}
        extra_context["can_open_replacement"] = request.user.has_perm(operations.PERM["cases"])
        return super().changelist_view(request, extra_context)

    def assisted_replacement_view(self, request):
        """An agent opens a replacement SIM for a customer (CT-004 step 5 rules)."""
        if not (request.user.is_staff and request.user.has_perm(operations.PERM["cases"])):
            raise PermissionDenied
        back = reverse("admin:sim_change_simtypechangecase_changelist")
        initial = {k: request.GET.get(k, "") for k in ("line", "reason")}
        form = admin_actions.AssistedReplacementForm(request.POST or None, initial=initial)
        if request.method == "POST" and form.is_valid():
            d = form.cleaned_data
            data = {"reason": d["reason"], "note": d["note"], "delivery_address": form.delivery_address()}
            try:
                case = replacement.create_assisted(request.user, d["line"], data)
            except TransitionError as exc:
                for field, error in getattr(exc, "errors", {}).items():
                    form.add_error(field if field in form.fields else None, error)
                form.add_error(None, f"{exc} ({exc.code})")
            else:
                messages.success(request, "Replacement opened. The customer must now be verified (Record identity "
                                          "verification), then confirm the £0 quote themselves.")
                return redirect(reverse("admin:sim_change_simtypechangecase_change", args=[case.pk]))
        context = {
            **self.admin_site.each_context(request), "title": "Open replacement SIM (assisted)",
            "opts": self.model._meta, "form": form, "back_url": back, "submit_label": "Open replacement",
            "intro": "Damaged SIM, deleted eSIM, lost / stolen (after a confirmed bar) or other. The usual checks "
                     "run: one request per line, no other change in progress, a fresh supplier read.",
        }
        return TemplateResponse(request, "admin/sim_change/staff_form.html", context)

    def change_view(self, request, object_id, form_url="", extra_context=None):
        case = self.get_object(request, object_id)
        extra_context = extra_context or {}
        if case is not None:
            extra_context["sim_change_actions"] = [
                {"label": a.label, "url": reverse("admin:sim_change_case_action", args=[case.uuid, a.key])}
                for a in admin_actions.actions_for(request.user, case)
            ]
            extra_context["sim_change_risk"] = {"tier": operations.case_risk_tier(case), "flags": case.risk_flags}
        return super().change_view(request, object_id, form_url, extra_context)

    def action_view(self, request, case_id, action):
        case = get_object_or_404(SimTypeChangeCase, uuid=case_id)
        spec = admin_actions.BY_KEY.get(action)
        if spec is None or not admin_actions.permitted(request.user, spec, case):
            raise PermissionDenied
        case_url = reverse("admin:sim_change_simtypechangecase_change", args=[case.pk])
        if not spec.available(case):
            messages.warning(request, "That step isn't available for this request any more.")
            return redirect(case_url)

        form = admin_actions.make_form(spec, case, request.POST or None)
        if request.method == "POST" and form.is_valid():
            try:
                message = spec.run(case, request.user, form.cleaned_data)
            except TransitionError as exc:
                form.add_error(None, f"{exc} ({exc.code})")
            else:
                messages.success(request, message)
                return redirect(case_url)

        delivery = None
        if spec.shows_address and case.delivery_snapshot_encrypted:
            # Access to the decrypted address is audited.
            delivery = address.delivery_address(case)
            SimTypeChangeEvent.objects.create(
                tenant=case.tenant, case=case, actor=request.user, actor_role="staff", kind="delivery_address_viewed",
                status_source=StatusSource.SUPPORT, version=case.version, detail={"action": spec.key},
            )
        context = {
            **self.admin_site.each_context(request),
            "title": spec.label,
            "opts": self.model._meta,
            "case": case,
            "case_url": case_url,
            "form": form,
            "action": spec,
            "delivery_address": delivery,
            "risk": {"tier": operations.case_risk_tier(case), "flags": case.risk_flags},
        }
        return TemplateResponse(request, "admin/sim_change/simtypechangecase/action_form.html", context)


@admin.register(CourierCheck)
class CourierCheckAdmin(ReadOnlyAdmin):
    """Recorded through the case's "Record courier tracking check" step only."""

    list_display = ("case", "outcome", "destination_matches", "checked_by", "checked_at")
    list_filter = ("outcome", "destination_matches")
    search_fields = ("case__uuid", "evidence_reference")


@admin.register(HandoverException)
class HandoverExceptionAdmin(ReadOnlyAdmin):
    """Requested and approved (by two different people) through the case's steps only."""

    list_display = ("case", "method", "requested_by", "approved_by", "approved_at", "withdrawn_at")
    list_filter = ("method",)
    search_fields = ("case__uuid",)


class IncidentEventInline(admin.TabularInline):
    model = LineSecurityIncidentEvent
    fields = ("created_at", "kind", "status_before", "status_after", "actor", "reason")
    readonly_fields = fields
    extra = 0
    can_delete = False
    ordering = ("created_at", "id")

    def has_add_permission(self, request, obj=None):
        return False


class IncidentCommandInline(admin.TabularInline):
    model = IncidentCommand
    fields = ("operation", "status", "authorised_by", "executed_by", "ticket_reference", "acknowledged_at")
    readonly_fields = fields
    extra = 0
    can_delete = False

    def has_add_permission(self, request, obj=None):
        return False


class IncidentReadInline(admin.TabularInline):
    """Every supplier read taken for the bar / restore, accepted or not (evidence)."""

    model = IncidentSupplierRead
    fields = ("created_at", "purpose", "accepted", "supplier_status", "sim_matches", "subscriber_matches",
              "subscriber_basis", "problems", "correlation_id", "read_at", "recorded_by")
    readonly_fields = fields
    extra = 0
    can_delete = False
    verbose_name_plural = "supplier reads (evidence)"

    def has_add_permission(self, request, obj=None):
        return False


class IncidentQueueFilter(admin.SimpleListFilter):
    title = "work queue"
    parameter_name = "queue"

    def lookups(self, request, model_admin):
        return [(a.key, a.label) for a in admin_actions.INCIDENT_ACTIONS]

    def queryset(self, request, queryset):
        action = admin_actions.INCIDENT_BY_KEY.get(self.value())
        if action is None:
            return queryset
        open_ones = queryset.exclude(status__in=LineSecurityIncident.CLOSED_STATUSES)
        return queryset.filter(pk__in=[i.pk for i in open_ones if action.available(i)])


class SwapCheckFilter(admin.SimpleListFilter):
    """Open incidents whose replacement SIM wasn't shown barred after the swap (G10)."""

    title = "new SIM after swap"
    parameter_name = "swap_check"

    def lookups(self, request, model_admin):
        return [("check", "Needs a check (active / unknown)"), ("barred", "Barred (expected)")]

    def queryset(self, request, queryset):
        NS = LineSecurityIncident.NewSimState
        if self.value() == "check":
            return queryset.exclude(status__in=LineSecurityIncident.CLOSED_STATUSES).filter(
                new_sim_state_after_swap__in=[NS.ACTIVE, NS.UNKNOWN])
        if self.value() == "barred":
            return queryset.filter(new_sim_state_after_swap=NS.BARRED)
        return queryset


@admin.register(LineSecurityIncident)
class LineSecurityIncidentAdmin(ReadOnlyAdmin):
    """Lost / stolen reports (CT-004) and their work queue.

    No field can be edited: every step is a button that goes through
    services.incidents, which enforces the bar rules and the three-person
    restore. Agent-assisted reports start from "Report lost / stolen SIM".
    """

    list_display = ("reference", "line", "reason", "report_channel", "status", "session_review",
                    "new_sim_state_after_swap", "reported_at", "barred_at")
    list_filter = (IncidentQueueFilter, SwapCheckFilter, "status", "reason", "report_channel")
    search_fields = ("reference", "line__uuid", "owner__email")
    exclude = ("risk_signals",)
    readonly_fields = ("session_review",)
    inlines = [IncidentCommandInline, IncidentReadInline, IncidentEventInline]

    @admin.display(description="Session review")
    def session_review(self, obj):
        """Unusual-session signals on a self-service report (Security reviews them)."""
        signals = (obj.risk_signals or {}).get("session_review") or []
        return ", ".join(incidents.SESSION_REVIEW.get(s, s) for s in signals) or "—"
    change_form_template = "admin/sim_change/linesecurityincident/change_form.html"
    change_list_template = "admin/sim_change/linesecurityincident/change_list.html"

    def get_urls(self):
        custom = [
            path("report/", self.admin_site.admin_view(self.report_view), name="sim_change_incident_report"),
            path("<uuid:incident_id>/action/<str:action>/", self.admin_site.admin_view(self.action_view),
                 name="sim_change_incident_action"),
        ]
        return custom + super().get_urls()

    def changelist_view(self, request, extra_context=None):
        extra_context = extra_context or {}
        extra_context["can_report"] = request.user.has_perm(incidents.PERM["report"])
        return super().changelist_view(request, extra_context)

    def change_view(self, request, object_id, form_url="", extra_context=None):
        incident = self.get_object(request, object_id)
        extra_context = extra_context or {}
        if incident is not None:
            actions = [
                {"label": a.label, "url": reverse("admin:sim_change_incident_action", args=[incident.uuid, a.key])}
                for a in admin_actions.incident_actions_for(request.user, incident)
            ]
            if (incident.status in (LineSecurityIncident.Status.BARRED, LineSecurityIncident.Status.SWAPPED)
                    and incident.replacement_case_id is None and request.user.has_perm(operations.PERM["cases"])):
                url = reverse("admin:sim_change_assisted_replacement")
                actions.append({"label": "Open replacement SIM for the customer",
                                "url": f"{url}?line={incident.line.uuid}&reason={incident.reason}"})
            extra_context["incident_actions"] = actions
            extra_context["restore_enabled"] = incidents.restore_enabled()
        return super().change_view(request, object_id, form_url, extra_context)

    def _page(self, request, title, form, back_url, submit, intro=""):
        context = {
            **self.admin_site.each_context(request), "title": title, "opts": self.model._meta, "form": form,
            "back_url": back_url, "submit_label": submit, "intro": intro,
        }
        return TemplateResponse(request, "admin/sim_change/staff_form.html", context)

    def action_view(self, request, incident_id, action):
        incident = get_object_or_404(LineSecurityIncident, uuid=incident_id)
        spec = admin_actions.INCIDENT_BY_KEY.get(action)
        if spec is None or not admin_actions.incident_permitted(request.user, spec):
            raise PermissionDenied
        back = reverse("admin:sim_change_linesecurityincident_change", args=[incident.pk])
        if not spec.available(incident):
            messages.warning(request, "That step isn't available for this incident any more.")
            return redirect(back)
        form = spec.form(request.POST or None)
        if request.method == "POST" and form.is_valid():
            try:
                message = spec.run(incident, request.user, form.cleaned_data)
            except incidents.IncidentError as exc:
                form.add_error(None, f"{exc.message} ({exc.code})")
            else:
                messages.success(request, message)
                return redirect(back)
        intro = f"Incident {incident.reference} · {incident.get_reason_display()} · {incident.get_status_display()}"
        return self._page(request, spec.label, form, back, spec.label, intro)

    def report_view(self, request):
        """Agent-assisted lost / stolen report for a customer who can't sign in (V1.2 §6)."""
        if not request.user.has_perm(incidents.PERM["report"]):
            raise PermissionDenied
        back = reverse("admin:sim_change_linesecurityincident_changelist")
        form = admin_actions.AssistedReportForm(request.POST or None)
        if request.method == "POST" and form.is_valid():
            d = form.cleaned_data
            note = f"ID check {d['id_check_reference']}. {d['note']}".strip()
            try:
                incident, created = incidents.report(d["line"], reported_by=request.user, reason=d["reason"],
                                                     channel=LineSecurityIncident.Channel.ASSISTED, request=request,
                                                     note=note)
            except incidents.IncidentError as exc:
                form.add_error(None, f"{exc.message} ({exc.code})")
            else:
                if created:
                    messages.success(request, f"Reported as {incident.reference}. Network Ops has been alerted to bar "
                                              "it; tell the customer it is NOT barred until it's confirmed.")
                else:
                    messages.warning(request, f"This line already has an open incident ({incident.reference}).")
                return redirect(reverse("admin:sim_change_linesecurityincident_change", args=[incident.pk]))
        return self._page(request, "Report lost / stolen SIM (assisted)", form, back, "Report and request bar",
                          "Only after the customer has passed the signed identity procedure. The bar is requested "
                          "at once; no second approver is needed.")


@admin.register(ProviderCommand)
class ProviderCommandAdmin(ReadOnlyAdmin):
    list_display = (
        "uuid", "case", "operation", "channel", "status", "authorised_by", "executed_by", "attempts", "created_at",
    )
    list_filter = ("status", "channel")


@admin.register(SupplierVerificationEvidence)
class SupplierVerificationEvidenceAdmin(ReadOnlyAdmin):
    list_display = ("case", "source", "binding_confirmed", "supplier_status", "fetched_at")
    exclude = ("target_serial_fingerprint", "old_serial_fingerprint")


@admin.register(StepUpGrant)
class StepUpGrantAdmin(ReadOnlyAdmin):
    list_display = (
        "uuid", "case", "subject", "purpose", "verification_method", "assurance_result", "verified_by",
        "approved_by", "issued_at", "expires_at", "consumed_at", "revoked_at",
    )
    list_filter = ("purpose", "verification_method", "assurance_result")


@admin.register(LineOperationLock)
class LineOperationLockAdmin(ReadOnlyAdmin):
    list_display = ("line", "operation", "reference", "acquired_at", "released_at", "stale_alerted_at")
    list_filter = ("operation", ("stale_alerted_at", admin.EmptyFieldListFilter))


@admin.register(SwapSimStock)
class SwapSimStockAdmin(ReadOnlyAdmin):
    list_display = ("sim", "sim_format", "status", "supplier_status", "supplier_pool_id", "reserved_case",
                    "reservation_expires_at", "source", "imported_at")
    list_filter = ("status", "sim_format", "supplier_pool_id")
    search_fields = ("sim__iccid",)
    actions = ("quarantine_selected",)

    def has_quarantine_permission(self, request):
        return request.user.has_perm(operations.PERM["stock"])

    @admin.action(description="Quarantine selected Swap SIMs (needs a Network Ops check)", permissions=["quarantine"])
    def quarantine_selected(self, request, queryset):
        done = 0
        for row in queryset:
            try:
                operations.quarantine_stock(row, actor=request.user, reason=f"Quarantined from the admin by {request.user}")
                done += 1
            except TransitionError as exc:
                messages.warning(request, f"{row}: {exc}")
        messages.success(request, f"Quarantined {done} Swap SIM(s).")


@admin.register(SimChangePlanEligibility)
class SimChangePlanEligibilityAdmin(admin.ModelAdmin):
    """Product enables plans per direction once Commercial has approved (v2.1 B5).

    Rows are versioned: add a new version rather than editing an old one.
    """

    list_display = ("plan", "version", "enabled", "psim_to_esim", "esim_to_psim", "effective_from", "approved_by")
    list_filter = ("enabled",)
    fields = ("plan", "version", "enabled", "psim_to_esim", "esim_to_psim", "effective_from",
              "approval_reference", "notes", "approved_by", "created_at")
    readonly_fields = ("approved_by", "created_at")

    def get_readonly_fields(self, request, obj=None):
        if obj is not None:  # existing versions are frozen
            return self.fields
        return self.readonly_fields

    def save_model(self, request, obj, form, change):
        if not change:
            obj.approved_by = request.user
        super().save_model(request, obj, form, change)

    def has_delete_permission(self, request, obj=None):
        return False
