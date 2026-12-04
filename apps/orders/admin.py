from django.contrib import admin
from .models import BqOrder, CheckoutPayment, StripeWebhookEvent
from django.utils.html import format_html
import json


@admin.register(BqOrder)
class BqOrderAdmin(admin.ModelAdmin):
    list_display = ("id", "get_email", "get_bequick_order_id", "get_total", "created_at")
    ordering = ("-created_at",)
    readonly_fields = ("formatted_json",)

    fieldsets = (
        ("Bq Order Payload", {
            "classes": ("collapse",),
            "fields": ("formatted_json",),
        }),
    )

    def get_email(self, obj):
        return obj.raw_data.get("billingAddress", {}).get("email", "-")
    get_email.short_description = "Email"

    def get_bequick_order_id(self, obj):
        return obj.raw_data.get("bequick_order_id", "-")
    get_bequick_order_id.short_description = "BeQuick Order ID"

    def get_total(self, obj):
        return obj.raw_data.get("totals", {}).get("total", "-")
    get_total.short_description = "Total"

    def formatted_json(self, obj):
        pretty = json.dumps(obj.raw_data, indent=4, sort_keys=True)
        return format_html(
            """
            <div style="
                background:#0f172a;
                color:#e5e7eb;
                padding:15px;
                border-radius:10px;
                font-family: monospace;
                font-size:13px;
                max-height:600px;
                overflow:auto;
                white-space:pre;
            ">{}</div>
            """,
            pretty
        )

    formatted_json.short_description = "Bq Order JSON Data"


@admin.register(CheckoutPayment)
class CheckoutPaymentAdmin(admin.ModelAdmin):
    list_display = (
        "order_ref", "email", "amount_display", "status",
        "processed", "sim_status", "created_at",
    )
    list_filter = ("status", "processed", "sim_status", "created_at")
    search_fields = ("order_ref", "email", "stripe_payment_intent_id")
    ordering = ("-created_at",)
    # Payment fields are read-only (CTO directive v1.3, U4/G1): an order is
    # marked paid only after its pinned Stripe payment has been checked, never
    # by editing it here. SIM activation re-checks the payment with Stripe too.
    readonly_fields = (
        "order_ref", "stripe_payment_intent_id", "created_at",
        "updated_at", "formatted_payload",
        "amount_pence", "currency", "status", "processed",
        "payment_verified_at", "payment_check_error",
        "sim_attempts", "sim_attempted_at", "sim_last_error",
    )

    fieldsets = (
        (None, {
            "fields": (
                "order_ref", "email", "amount_pence", "currency",
                "status", "processed", "stripe_payment_intent_id",
                "created_at", "updated_at",
            ),
        }),
        ("Payment check (Stripe)", {
            "description": (
                "Set only by the server after asking Stripe about this order's own payment. "
                "A refusal reason here means the order was NOT marked paid."
            ),
            "fields": ("payment_verified_at", "payment_check_error"),
        }),
        ("SIM activation (Transatel)", {
            "description": (
                "Set by the server after payment. If an alert says the order needs review: "
                "check Transatel first, then set Sim status to 'Handled manually' "
                "(fixed by hand) or 'Pending' (let the server try again). "
                "'Held' means the supplier write switch is off: it continues by itself once the switch is on."
            ),
            "fields": ("sim_status", "sim_attempts", "sim_attempted_at", "sim_last_error"),
        }),
        ("Full Cart / Billing Payload", {
            "classes": ("collapse",),
            "fields": ("formatted_payload",),
        }),
    )

    def amount_display(self, obj):
        return f"£{obj.amount_pence / 100:.2f}"
    amount_display.short_description = "Amount"

    def formatted_payload(self, obj):
        pretty = json.dumps(obj.payload, indent=4, sort_keys=True)
        return format_html(
            """
            <div style="
                background:#0f172a;
                color:#e5e7eb;
                padding:15px;
                border-radius:10px;
                font-family: monospace;
                font-size:13px;
                max-height:600px;
                overflow:auto;
                white-space:pre;
            ">{}</div>
            """,
            pretty
        )
    formatted_payload.short_description = "Cart/Billing JSON"

@admin.register(StripeWebhookEvent)
class StripeWebhookEventAdmin(admin.ModelAdmin):
    """Read-only log of Stripe checkout events already handled (replays are ignored)."""

    list_display = ("event_id", "event_type", "order_ref", "received_at")
    list_filter = ("event_type",)
    search_fields = ("event_id", "order_ref")
    readonly_fields = ("event_id", "event_type", "order_ref", "received_at")

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
