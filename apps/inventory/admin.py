from django.contrib import admin

from .models import StockMovement, StockPosition, StockReservation


class _ReadOnly(admin.ModelAdmin):
    """Stock only moves through apps/inventory/services.py."""

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(StockPosition)
class StockPositionAdmin(_ReadOnly):
    list_display = ("variant", "on_hand", "allocated", "quarantined", "damaged", "opening_recorded_at",
                    "opening_verified_at")
    search_fields = ("variant__sku", "variant__product__name")


@admin.register(StockReservation)
class StockReservationAdmin(_ReadOnly):
    list_display = ("payment", "origin_line_id", "position", "quantity", "status", "expires_at")
    list_filter = ("status",)
    search_fields = ("payment__order_ref",)


@admin.register(StockMovement)
class StockMovementAdmin(_ReadOnly):
    list_display = ("created_at", "position", "kind", "quantity", "on_hand_delta", "allocated_delta",
                    "quarantined_delta", "damaged_delta", "reference", "actor")
    list_filter = ("kind",)
    search_fields = ("reference", "idempotency_key")
