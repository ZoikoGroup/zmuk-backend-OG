from django import forms
from django.contrib import admin

from . import slot_release
from .models import BqOrder, CheckoutPayment, LineSlotRelease, OrderItem, StripeWebhookEvent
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


class OrderItemInline(admin.TabularInline):
    """Immutable line snapshots (Returns Addendum Q1): view only."""

    model = OrderItem
    extra = 0
    can_delete = False
    fields = ("line_no", "kind", "name", "sku", "quantity", "unit_gross_pence", "discount_pence",
              "paid_pence", "paid_vat_pence", "delivery_pence", "source", "review_status", "review_note")
    readonly_fields = fields

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(OrderItem)
class OrderItemAdmin(admin.ModelAdmin):
    """Finance checks flagged snapshots here; amounts can never be edited."""

    list_display = ("payment", "line_no", "kind", "name", "quantity", "paid_pence", "source", "review_status")
    list_filter = ("review_status", "kind", "source")
    search_fields = ("payment__order_ref", "sku", "name")
    readonly_fields = [f.name for f in OrderItem._meta.fields
                       if f.name not in ("review_status", "review_note")] + ["reviewed_by", "reviewed_at"]

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return request.user.has_perm("orders.review_order_item")

    def save_model(self, request, obj, form, change):
        from django.utils import timezone

        obj.reviewed_by, obj.reviewed_at = request.user, timezone.now()
        obj.save(update_fields=["review_status", "review_note", "reviewed_by", "reviewed_at"])


@admin.register(CheckoutPayment)
class CheckoutPaymentAdmin(admin.ModelAdmin):
    inlines = [OrderItemInline]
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

class _ReleaseForm(forms.ModelForm):
    """Base for the two release steps: the service does the work in clean(),
    so a refusal shows on the form and nothing is saved by the admin itself."""

    user = None  # set per request in LineSlotReleaseAdmin.get_form

    class Meta:
        model = LineSlotRelease
        fields = []

    def _run(self, call):
        try:
            self.instance = call()
        except slot_release.ReleaseRefused as exc:
            raise forms.ValidationError(exc.message, code=exc.code)


class FinanceReleaseForm(_ReleaseForm):
    order_ref = forms.CharField(max_length=24, label="Order reference", help_text="The website order, CHK-…")
    refund_id = forms.CharField(
        max_length=255, label="Stripe refund ID",
        help_text="re_… from the Stripe dashboard. The server checks with Stripe that this refund belongs to "
                  "the order's own payment, has succeeded and covers the full order amount and currency.",
    )
    finance_note = forms.CharField(widget=forms.Textarea(attrs={"rows": 3}), required=False, label="Note")

    def clean(self):
        data = super().clean()
        if not self.errors:
            self._run(lambda: slot_release.finance_verify(
                self.user, data["order_ref"], data["refund_id"], data.get("finance_note", "")))
        return data


class OperationsReleaseForm(_ReleaseForm):
    DECISIONS = [("release", "Release the slots"), ("escalate", "Escalate — keep the slots")]
    decision = forms.ChoiceField(choices=DECISIONS, widget=forms.RadioSelect, initial="release")
    no_line_active = forms.BooleanField(
        required=False, label="No line from this order is active or pending on Transatel/Auriga")
    no_supplier_command = forms.BooleanField(
        required=False, label="No Transatel order or activation for this order was accepted or is in progress")
    order_on_hold = forms.BooleanField(
        required=False, label="The order is on hold / cancelled and must never be activated")
    supplier_check_reference = forms.CharField(
        max_length=128, required=False, label="Transatel/Auriga check reference",
        help_text="Ticket or Auriga reference for the check you did.")
    note = forms.CharField(widget=forms.Textarea(attrs={"rows": 3}), required=False,
                           help_text="Required when escalating.")

    def clean(self):
        data = super().clean()
        if self.errors:
            return data
        pk = self.instance.pk
        if data.get("decision") == "escalate":
            self._run(lambda: slot_release.escalate(self.user, pk, data.get("note", "")))
        else:
            confirmation = slot_release.OperationsConfirmation(
                no_line_active=data.get("no_line_active", False),
                no_supplier_command=data.get("no_supplier_command", False),
                order_on_hold=data.get("order_on_hold", False),
                supplier_check_reference=data.get("supplier_check_reference", ""),
                note=data.get("note", ""),
            )
            self._run(lambda: slot_release.operations_release(self.user, pk, confirmation))
        return data


@admin.register(LineSlotRelease)
class LineSlotReleaseAdmin(admin.ModelAdmin):
    """Two-person release of a refunded order's line slots (CTO Addendum V1.4 §6.3).

    Finance: Add → order reference + Stripe refund ID. Operations (a different
    person): open the release → confirm the Transatel checks → Release, or
    Escalate if anything is unclear. Every step is audited; rows are never
    edited or deleted by hand.
    """

    list_display = ("order_ref", "status", "slots_held", "slots_released", "refund_id",
                    "finance_by", "operations_by", "created_at")
    list_filter = ("status",)
    search_fields = ("order_ref", "refund_id", "charge_id")
    ALL_FIELDS = (
        "order_ref", "status", "slots_held", "refund_id", "charge_id", "refund_amount_pence", "refund_currency",
        "finance_by", "finance_at", "finance_note", "operations_by", "operations_at", "supplier_check_reference",
        "operations_note", "slots_released", "escalated_by", "escalated_at", "escalation_note", "created_at",
    )

    def get_readonly_fields(self, request, obj=None):
        return () if obj is None else self.ALL_FIELDS

    def get_fields(self, request, obj=None):
        form = self.get_form(request, obj)
        return list(form.base_fields) + list(self.get_readonly_fields(request, obj))

    def get_fieldsets(self, request, obj=None):
        return [(None, {"fields": self.get_fields(request, obj)})]

    def _awaiting(self, obj):
        return obj is not None and obj.status == LineSlotRelease.Status.AWAITING_OPERATIONS

    def get_form(self, request, obj=None, change=False, **kwargs):
        if obj is None:
            base = FinanceReleaseForm
        elif self._awaiting(obj):
            base = OperationsReleaseForm
        else:
            base = _ReleaseForm
        return type(base.__name__, (base,), {"user": request.user})

    def has_add_permission(self, request):
        return request.user.has_perm(slot_release.FINANCE_PERM)

    def has_change_permission(self, request, obj=None):
        allowed = (request.user.has_perm(slot_release.OPERATIONS_PERM)
                   or request.user.has_perm(slot_release.FINANCE_PERM))
        return allowed and (obj is None or self._awaiting(obj))

    def has_delete_permission(self, request, obj=None):
        return False

    def save_model(self, request, obj, form, change):
        pass  # already saved by apps/orders/slot_release.py inside the form's clean()

    def save_related(self, request, form, formsets, change):
        pass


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
