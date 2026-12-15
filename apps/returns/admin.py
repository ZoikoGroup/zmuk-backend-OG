"""Staff views for returns. Read-only: every change goes through apps/returns/services
(cases, intake, refunds), which enforce the status rules and separation of duties."""

from django.contrib import admin

from .models import (ManualRefundEntry, RefundAllocation, ReturnCase, ReturnEvent, ReturnIntake, ReturnItem,
                     StripeRefund)


class _ReadOnly(admin.ModelAdmin):
    def has_add_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False


class _ReadOnlyInline(admin.TabularInline):
    extra = 0
    can_delete = False

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False


class ReturnItemInline(_ReadOnlyInline):
    model = ReturnItem
    fields = ("order_item", "quantity", "serial_number", "condition_note")
    readonly_fields = fields


class RefundAllocationInline(_ReadOnlyInline):
    model = RefundAllocation
    fields = ("kind", "order_item", "amount_pence", "status", "maker", "checker", "stripe_refund")
    readonly_fields = fields


class ReturnEventInline(_ReadOnlyInline):
    model = ReturnEvent
    fields = ("created_at", "kind", "from_status", "to_status", "actor", "actor_role", "reason")
    readonly_fields = fields


@admin.register(ReturnCase)
class ReturnCaseAdmin(_ReadOnly):
    """The staff queue: soonest advisory deadline first (never an automatic refusal)."""

    list_display = ("reference", "payment", "reason", "status", "entitlement", "logistics_status",
                    "financial_status", "next_deadline", "next_deadline_label", "deadline_needs_review")
    list_filter = ("status", "entitlement", "logistics_status", "financial_status", "reason",
                   "deadline_needs_review", "channel")
    search_fields = ("reference", "payment__order_ref")
    ordering = ("next_deadline", "created_at")
    inlines = [ReturnItemInline, RefundAllocationInline, ReturnEventInline]
    readonly_fields = [f.name for f in ReturnCase._meta.fields]


@admin.register(ReturnIntake)
class ReturnIntakeAdmin(_ReadOnly):
    list_display = ("reference", "received_at", "channel", "notice_kind", "agent", "verification")
    list_filter = ("verification", "channel", "notice_kind")
    search_fields = ("reference", "claimed_order_ref", "contact_email")
    readonly_fields = [f.name for f in ReturnIntake._meta.fields]


@admin.register(StripeRefund)
class StripeRefundAdmin(_ReadOnly):
    list_display = ("refund_id", "payment", "amount_pence", "currency", "status", "case", "last_synced_at")
    list_filter = ("status",)
    search_fields = ("refund_id", "payment__order_ref", "payment_intent_id")
    readonly_fields = [f.name for f in StripeRefund._meta.fields]


@admin.register(ManualRefundEntry)
class ManualRefundEntryAdmin(_ReadOnly):
    """The temporary manual refund register (read-only: entries change only through the staff API)."""

    list_display = ("reference", "case", "payment", "refund_id", "amount_pence", "stripe_status", "status",
                    "due_on", "paid_late", "entered_by", "checked_by", "entered_at")
    list_filter = ("status", "stripe_status", "paid_late", "completes_case")
    search_fields = ("reference", "refund_id", "case__reference", "payment__order_ref")
    readonly_fields = [f.name for f in ManualRefundEntry._meta.fields]
