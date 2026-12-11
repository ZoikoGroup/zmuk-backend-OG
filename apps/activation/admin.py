"""Admin for the legacy Activate-your-SIM data (CTO ZMUK-ACT-001 D10, A15).

* `SimActivation` rows are historic form submissions holding personal data.
  They are frozen: read-only for everyone (no add, change or delete, so no
  silent bulk deletion), and visible only to staff with the
  `activation.view_legacy_activation` permission, until the DPO approves
  their retention and disposal. The old plain-text code column is never
  shown, even to those staff.
* `EmailOtp` (hashed codes) is deliberately not registered, so it can't be
  browsed in the admin at all.
* Status and set-up (ZMUK-ACT-001): assistance cases are the support work
  queue (only status, handler and resolution note can be changed); guest
  passes and service-live notices are read-only records.
"""

from django.contrib import admin

from .models import ActivationAssistanceCase, OrderAccessGrant, ServiceLiveNotice, SimActivation

LEGACY_PERMISSION = "activation.view_legacy_activation"


@admin.register(SimActivation)
class SimActivationAdmin(admin.ModelAdmin):
    list_display = (
        "username",
        "email",
        "sim_serial",
        "zoiko_package",
        "created_at",
    )

    search_fields = (
        "username",
        "email",
        "sim_serial",
    )

    list_filter = (
        "zoiko_package",
        "created_at",
    )

    exclude = ("otp",)
    actions = None

    def get_readonly_fields(self, request, obj=None):
        return [f.name for f in self.model._meta.fields if f.name != "otp"]

    def _may_view(self, request) -> bool:
        return request.user.is_active and request.user.is_staff and request.user.has_perm(LEGACY_PERMISSION)

    def has_module_permission(self, request):
        return self._may_view(request)

    def has_view_permission(self, request, obj=None):
        return self._may_view(request)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class _ReadOnly(admin.ModelAdmin):
    actions = None

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(ActivationAssistanceCase)
class ActivationAssistanceCaseAdmin(admin.ModelAdmin):
    """Support work queue. Check the order, SIM allocation and supplier state
    before contacting the customer; never activate an unidentified or unpaid
    SIM from here (D2)."""

    list_display = ("reference", "kind", "status", "channel", "order_ref", "handled_by", "created_at")
    list_filter = ("status", "kind", "channel", "created_at")
    search_fields = ("reference", "order_ref")
    readonly_fields = ("reference", "subject_key", "order_ref", "user", "channel", "kind", "evidence",
                       "created_at", "updated_at")
    fields = readonly_fields[:7] + ("status", "handled_by", "resolution_note", "created_at", "updated_at")
    actions = None

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(OrderAccessGrant)
class OrderAccessGrantAdmin(_ReadOnly):
    list_display = ("order_ref", "created_at", "expires_at", "revoked_at", "sim_match_attempts", "sim_matched_at")
    search_fields = ("order_ref",)
    list_filter = ("created_at",)
    exclude = ("secret_hash", "user_agent_hash")


@admin.register(ServiceLiveNotice)
class ServiceLiveNoticeAdmin(_ReadOnly):
    list_display = ("line", "status", "attempts", "last_error", "created_at", "sent_at")
    list_filter = ("status",)
