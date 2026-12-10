import base64

from django import forms
from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404
from django.db import transaction
from django.shortcuts import redirect, render
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.utils.html import format_html
from django.utils.safestring import mark_safe

from . import credentials, supplier_switch
from .csv_import import CsvImportError, import_sims
from .models import (
    Order, Sim, SimNetworkAction, SimReservation, SupplierWriteSwitch, SupplierWriteSwitchChange,
)


class CsvImportForm(forms.Form):
    csv_file = forms.FileField(
        label="Park CSV file",
        help_text="The Transatel export (semicolon-delimited). Rows are matched on ICCID: "
                  "existing SIMs are updated, new ones are created.",
    )


@admin.register(Sim)
class SimAdmin(admin.ModelAdmin):
    change_list_template = "admin/sims/sim_changelist.html"

    list_display = (
        "iccid", "msisdn", "type_of_sim", "colored_status", "inventory",
        "order_reference", "prepaid_status",
        "subscriber", "customer_account", "first_activation_date", "last_seen_date",
    )
    list_display_links = ("iccid",)
    list_filter = (
        "inventory", "provisioning_status", "prepaid_status", "type_of_sim",
        "group", "customer_account",
    )
    search_fields = (
        "iccid", "imsi", "msisdn", "serial_number", "subscriber", "reference",
        "subscriber_number", "last_imei",
    )
    date_hierarchy = "first_activation_date"
    list_per_page = 50
    ordering = ("provisioning_status", "-first_activation_date")

    readonly_fields = (
        "imported_at", "activated_at", "activation_transaction_id",
        "esim_qr_preview", "esim_qr_fetched_at", "esim_qr_emailed",
        "psim_details_emailed",
        # Credentials are never edited by hand.
        "esim_qr_value", "esim_activation_code", "esim_smdp_address",
    )
    CREDENTIAL_SECTION = "eSIM QR / LPA"
    fieldsets = (
        ("Identity", {
            "fields": ("iccid", "serial_number", "imsi", "msisdn", "type_of_sim", "sim_reference"),
        }),
        ("Status", {"fields": ("provisioning_status", "prepaid_status")}),
        ("Fulfilment", {
            "fields": ("inventory", "order_reference", "activated_at",
                       "activation_transaction_id"),
        }),
        ("eSIM QR / LPA", {
            "description": "Populated after activation, eSIMs only — physical SIMs never get a QR.",
            "fields": ("esim_qr_preview", "esim_qr_value", "esim_activation_code",
                       "esim_smdp_address", "esim_qr_status", "esim_qr_fetched_at",
                       "esim_qr_emailed"),
        }),
        ("pSIM details email", {
            "description": "ICCID/IMSI/MSISDN emailed to the order's billing_email, physical SIMs only.",
            "fields": ("psim_details_emailed",),
        }),
        ("Owner / account", {
            "fields": ("subscriber", "company", "reference", "customer_account", "group", "point_of_sale"),
        }),
        ("Dates", {"fields": ("first_activation_date", "last_action_date", "last_seen_date")}),
        ("Service", {
            "fields": ("provisioning_action_number", "subscriber_number", "service_pack",
                       "service_profile", "rate_plan"),
        }),
        ("Network / device", {
            "fields": ("last_imei", "last_origin_country", "last_mcc", "last_mnc",
                       "last_rat", "last_destination"),
        }),
        ("Usage", {"fields": ("data_usage_gb", "voice_usage", "sms_usage", "mms_usage")}),
        ("Bookkeeping", {"fields": ("imported_at",)}),
    )

    def get_fieldsets(self, request, obj=None):
        """Staff without `sims.view_esim_credentials` never see credential fields
        (CTO Directive 28 Nov 2026, R1)."""
        fieldsets = super().get_fieldsets(request, obj)
        if credentials.can_view_credentials(request.user):
            return fieldsets
        return [fs for fs in fieldsets if fs[0] != self.CREDENTIAL_SECTION]

    @admin.display(description="QR code")
    def esim_qr_preview(self, obj):
        if not (obj.esim_qr_image or obj.esim_qr_data_url):
            return "—"
        # Served by the authenticated admin view, never the public /media/ route.
        return format_html(
            '<img src="{}" alt="eSIM QR" style="width:160px;height:160px;'
            'border:1px solid #ddd;border-radius:6px" />',
            reverse("admin:sims_sim_esim_qr", args=[obj.pk]),
        )

    def esim_qr_view(self, request, pk):
        """The QR image, for staff with `sims.view_esim_credentials` only. Not cached."""
        if not credentials.can_view_credentials(request.user):
            raise PermissionDenied
        sim = get_object_or_404(Sim, pk=pk)
        png = None
        if sim.esim_qr_image:
            with sim.esim_qr_image.open("rb") as fh:
                png = fh.read()
        elif sim.esim_qr_data_url and "base64," in sim.esim_qr_data_url:
            png = base64.b64decode(sim.esim_qr_data_url.split("base64,", 1)[1])
        if not png:
            raise Http404("No QR image for this SIM")
        response = HttpResponse(png, content_type="image/png")
        response["Cache-Control"] = "no-store"
        response["Referrer-Policy"] = "no-referrer"
        return response

    _STATUS_COLORS = {
        "Active": "#1a7f37",
        "Suspended": "#9a6700",
        "Terminated": "#b42318",
        "Available": "#57606a",
    }

    @admin.display(description="Provisioning status", ordering="provisioning_status")
    def colored_status(self, obj):
        color = self._STATUS_COLORS.get(obj.provisioning_status, "#57606a")
        return format_html(
            '<b style="color:{}">{}</b>', color, obj.provisioning_status or "—"
        )

    # --- CSV import wiring ---
    def get_urls(self):
        urls = super().get_urls()
        custom = [
            path("import-csv/", self.admin_site.admin_view(self.import_csv_view),
                 name="sims_sim_import_csv"),
            path("<int:pk>/esim-qr/", self.admin_site.admin_view(self.esim_qr_view),
                 name="sims_sim_esim_qr"),
        ]
        return custom + urls

    def import_csv_view(self, request):
        if request.method == "POST":
            form = CsvImportForm(request.POST, request.FILES)
            if form.is_valid():
                raw = form.cleaned_data["csv_file"].read()
                try:
                    with transaction.atomic():
                        result = import_sims(raw)
                except CsvImportError as exc:
                    self.message_user(request, str(exc), level=messages.ERROR)
                    return redirect("..")

                self.message_user(
                    request,
                    f"Import complete: {result['created']} created, "
                    f"{result['updated']} updated, {result['skipped']} skipped.",
                    level=messages.SUCCESS,
                )
                for err in result["errors"][:10]:
                    self.message_user(request, err, level=messages.WARNING)
                if len(result["errors"]) > 10:
                    self.message_user(
                        request,
                        f"...and {len(result['errors']) - 10} more row warnings.",
                        level=messages.WARNING,
                    )
                return redirect("..")
        else:
            form = CsvImportForm()

        context = {
            **self.admin_site.each_context(request),
            "title": "Import SIM park CSV",
            "form": form,
            "opts": self.model._meta,
        }
        return TemplateResponse(request, "admin/sims/import_csv.html", context)


@admin.register(SimReservation)
class SimReservationAdmin(admin.ModelAdmin):
    list_display = ("sim", "cart_key", "session_id", "expires_at", "created_at")
    list_filter = ("expires_at", "created_at")
    search_fields = ("cart_key", "session_id", "sim__iccid", "sim__msisdn")
    date_hierarchy = "expires_at"
    autocomplete_fields = ("sim",)


@admin.register(Order)
class OrderAdmin(admin.ModelAdmin):
    list_display = ("order_reference", "email", "billing_email", "status", "country_code", "created_at", "updated_at")
    list_filter = ("status", "country_code", "created_at")
    search_fields = ("order_reference", "email", "billing_email", "user_id")
    date_hierarchy = "created_at"
    readonly_fields = (
        "order_reference", "email", "billing_email", "user_id", "country_code",
        "qr_codes_preview", "payload", "subscriber", "assigned", "errors",
        "created_at", "updated_at",
    )
    fieldsets = (
        ("Order", {"fields": ("order_reference", "status", "email", "billing_email", "user_id", "country_code")}),
        ("eSIM QR codes", {
            "description": "One panel per SIM in this order (from the `assigned` snapshot below). "
                            "Physical SIMs never get a QR — only eSIM lines show one.",
            "fields": ("qr_codes_preview",),
        }),
        ("Request", {"fields": ("payload", "subscriber")}),
        ("Result", {"fields": ("assigned", "errors")}),
        ("Bookkeeping", {"fields": ("created_at", "updated_at")}),
    )

    @admin.display(description="eSIM QR codes")
    def qr_codes_preview(self, obj):
        assigned = obj.assigned or []
        if not assigned:
            return "No SIMs assigned to this order yet."

        iccids = [a.get("iccid") for a in assigned if a.get("iccid")]
        sims_by_iccid = {s.iccid: s for s in Sim.objects.filter(iccid__in=iccids)}

        panels = []
        for a in assigned:
            iccid = a.get("iccid", "") or "(no iccid)"
            msisdn = a.get("msisdn", "") or ""
            sim = sims_by_iccid.get(iccid)
            sim_type = (sim.sim_type_key if sim else a.get("sim_type", "")) or ""

            if sim_type != "esim":
                panels.append(format_html(
                    '<div style="display:inline-block;margin:8px;padding:14px 18px;'
                    'border:1px solid #e0e0e0;border-radius:8px;vertical-align:top;'
                    'background:#fafafa">'
                    '<div style="font-size:12px;color:#888;text-transform:uppercase;'
                    'letter-spacing:.03em">Physical SIM — no QR</div>'
                    '<code style="font-size:12px">{}</code><br/>'
                    '<span style="font-size:12px;color:#666">{}</span>'
                    "</div>",
                    iccid, msisdn or "no MSISDN",
                ))
                continue

            if sim and (sim.esim_qr_image or sim.esim_qr_data_url):
                panels.append(format_html(
                    '<div style="display:inline-block;margin:8px;padding:14px;'
                    'border:1px solid #ddd;border-radius:8px;text-align:center;'
                    'vertical-align:top">'
                    '<img src="{}" alt="eSIM QR" style="width:180px;height:180px;'
                    'border-radius:4px" /><br/>'
                    '<code style="font-size:11px">{}</code><br/>'
                    '<span style="font-size:12px;color:#666">{}</span>'
                    "</div>",
                    reverse("admin:sims_sim_esim_qr", args=[sim.pk]), iccid, msisdn or "",
                ))
            else:
                qr_status = sim.esim_qr_status if sim else ""
                panels.append(format_html(
                    '<div style="display:inline-block;margin:8px;padding:14px 18px;'
                    'max-width:260px;border-left:3px solid #ffc107;background:#fff3cd;'
                    'border-radius:4px;vertical-align:top">'
                    '<strong>eSIM {}</strong><br/>'
                    '<span style="font-size:13px;color:#665;">QR not generated yet{}. '
                    "Run <code>python manage.py send_esim_qr</code> to fetch it once "
                    "Transatel has provisioned the profile (usually a few seconds to a "
                    "couple of minutes after activation).</span>"
                    "</div>",
                    iccid, f" (status: {qr_status})" if qr_status else "",
                ))

        # Each entry in `panels` was already built with format_html(), so its
        # contents are escaped. We only need to join them and drop them into
        # the wrapping div — using format_html() here (instead of raw string
        # concatenation + mark_safe()) means nothing bypasses escaping if
        # this method is ever changed to include unescaped values later.
        joined_panels = mark_safe("".join(panels))  # nosemgrep: avoid-mark-safe -- panels pre-escaped via format_html(), mark_safe only needed to avoid double-escaping the join
        return format_html(
            '<div style="display:flex;flex-wrap:wrap;gap:4px">{}</div>',
            joined_panels,
        )

    def get_fieldsets(self, request, obj=None):
        """The QR panel is shown only to staff with `sims.view_esim_credentials`."""
        fieldsets = super().get_fieldsets(request, obj)
        if credentials.can_view_credentials(request.user):
            return fieldsets
        return [fs for fs in fieldsets if fs[0] != "eSIM QR codes"]

    def has_add_permission(self, request):
        # Orders are only ever created by the checkout flow.
        return False


# ── Supplier write switch (CTO directive v1.3, U4/G4) ────────────────────

class SupplierWriteSwitchForm(forms.ModelForm):
    """ON/OFF plus a reason that must be written fresh for every change."""

    change_reason = forms.CharField(
        label="Reason for this change",
        widget=forms.Textarea(attrs={"rows": 3, "cols": 80}),
        min_length=supplier_switch.MIN_REASON_LENGTH,
        help_text="Required. Who approved it and why, e.g. \"G1 live payment checks passed; "
                  "approved by Head of Security\". Kept permanently in the history below.",
    )
    change_reference = forms.CharField(
        label="Reference", required=False, max_length=100,
        help_text="Optional: incident / ticket / approval reference, e.g. U4-INC-001.",
    )

    class Meta:
        model = SupplierWriteSwitch
        fields = ["enabled"]


class SupplierWriteSwitchChangeInline(admin.TabularInline):
    model = SupplierWriteSwitchChange
    extra = 0
    can_delete = False
    fields = ("changed_at", "changed_by_name", "previous", "enabled", "reason", "reference")
    readonly_fields = fields
    ordering = ("-changed_at", "-pk")
    verbose_name_plural = "History (permanent, cannot be edited)"

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_view_permission(self, request, obj=None):
        return request.user.has_perm("sims.view_supplierwriteswitch") or             request.user.has_perm("sims.change_supplierwriteswitch")


@admin.register(SupplierWriteSwitch)
class SupplierWriteSwitchAdmin(admin.ModelAdmin):
    """Turn Transatel changes for a journey ON or OFF — a recorded decision.

    Only staff with the "Can change supplier write switch" permission (give it
    to named Network Ops / Security people only) can switch. A reason is
    required every time, and each change is kept in the history. Turning the
    purchase switch ON releases the orders that were held while it was off;
    each is still checked with Stripe before anything is sent.
    """

    form = SupplierWriteSwitchForm
    list_display = ("journey", "state", "changed_by", "changed_at", "reference")
    readonly_fields = ("journey", "reason", "reference", "changed_by", "changed_at", "held_orders")
    fieldsets = (
        (None, {
            "description": (
                "OFF (the default): nothing is sent to Transatel for this journey and paid orders wait as "
                "'Held'. ON: activations are sent. Switching OFF stops new requests immediately; anything "
                "already sent to Transatel is not undone."
            ),
            "fields": ("journey", "enabled", "change_reason", "change_reference"),
        }),
        ("Latest change", {"fields": ("reason", "reference", "changed_by", "changed_at", "held_orders")}),
    )
    inlines = [SupplierWriteSwitchChangeInline]

    @admin.display(description="State")
    def state(self, obj):
        colour = "#15803d" if obj.enabled else "#b91c1c"
        return format_html('<b style="color:{}">{}</b>', colour, "ON" if obj.enabled else "OFF")

    @admin.display(description="Orders held now")
    def held_orders(self, obj):
        if obj is None or obj.journey != SupplierWriteSwitch.JOURNEY_PURCHASE:
            return "-"
        from apps.orders.sim_fulfilment import held_payments

        return held_payments().count()

    def has_add_permission(self, request):
        return False  # one row per journey, created by migration

    def has_delete_permission(self, request, obj=None):
        return False

    def save_model(self, request, obj, form, change):
        # Saved through set_switch so the change and its author are recorded.
        switch = supplier_switch.set_switch(
            obj.journey,
            form.cleaned_data["enabled"],
            reason=form.cleaned_data["change_reason"],
            reference=form.cleaned_data.get("change_reference", ""),
            user=request.user,
        )
        obj.refresh_from_db()
        if switch.enabled and switch.journey == SupplierWriteSwitch.JOURNEY_PURCHASE:
            from apps.orders.sim_fulfilment import release_held

            released = release_held()
            if released:
                messages.info(request, f"{released} held order(s) released for activation.")


@admin.register(SupplierWriteSwitchChange)
class SupplierWriteSwitchChangeAdmin(admin.ModelAdmin):
    """Read-only history of every switch change."""

    list_display = ("changed_at", "switch", "previous", "enabled", "changed_by_name", "reference")
    list_filter = ("switch", "enabled")
    readonly_fields = ("switch", "previous", "enabled", "reason", "reference", "changed_by",
                       "changed_by_name", "changed_at")

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(SimNetworkAction)
class SimNetworkActionAdmin(admin.ModelAdmin):
    """Read-only audit of staff reactivate / suspend requests (CT-004 G8 / F3)."""

    list_display = ["created_at", "action", "iccid_masked", "requested_by_name", "ticket_reference", "outcome"]
    list_filter = ["action", "outcome"]
    search_fields = ["iccid_masked", "requested_by_name", "ticket_reference"]

    def get_readonly_fields(self, request, obj=None):
        return [f.name for f in self.model._meta.fields]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
