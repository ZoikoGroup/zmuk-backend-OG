from django.contrib import admin

from .models import DeliveryEvidence, Shipment, ShipmentItem


class ShipmentItemInline(admin.TabularInline):
    model = ShipmentItem
    extra = 0
    can_delete = False
    readonly_fields = ("order_item", "quantity", "serial_number", "created_at")

    def has_add_permission(self, request, obj=None):
        return False


class DeliveryEvidenceInline(admin.TabularInline):
    model = DeliveryEvidence
    fk_name = "shipment"
    extra = 0
    can_delete = False
    fields = ("kind", "source", "confidence", "occurred_at", "safe_place", "checked_by",
              "second_review", "second_review_reason", "second_reviewed_by")
    readonly_fields = fields

    def has_add_permission(self, request, obj=None):
        return False


@admin.register(Shipment)
class ShipmentAdmin(admin.ModelAdmin):
    """View only here; writes go through apps/shipments/services.py."""

    list_display = ("payment", "carrier", "tracking_reference", "status", "dispatched_at", "created_at")
    list_filter = ("status", "carrier")
    search_fields = ("payment__order_ref", "tracking_reference")
    inlines = [ShipmentItemInline, DeliveryEvidenceInline]
    readonly_fields = [f.name for f in Shipment._meta.fields]

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(DeliveryEvidence)
class DeliveryEvidenceAdmin(admin.ModelAdmin):
    list_display = ("shipment", "kind", "source", "confidence", "occurred_at", "second_review")
    list_filter = ("second_review", "confidence", "kind", "source")
    search_fields = ("shipment__payment__order_ref", "consignment")
    readonly_fields = [f.name for f in DeliveryEvidence._meta.fields]

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False
