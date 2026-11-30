"""Serializers for the SIM ordering API."""

from __future__ import annotations

from rest_framework import serializers

from .credentials import DELIVERY_MESSAGE, mask_iccid, mask_msisdn
from .models import Order, Sim


class SimSerializer(serializers.ModelSerializer):
    sim_type = serializers.CharField(source="sim_type_key", read_only=True)

    class Meta:
        model = Sim
        fields = [
            "id", "iccid", "msisdn", "type_of_sim", "sim_type",
            "provisioning_status", "inventory", "order_reference",
            "activated_at", "activation_transaction_id",
        ]
        read_only_fields = fields


class LatestAvailableSimSerializer(serializers.ModelSerializer):
    """Payload for the availability lookup (read-only; no reservation).

    `type_of_sim` is the raw park-export value ("eUICC" / "UICC"); `sim_type`
    is the normalised "esim" / "psim" the storefront uses.
    """

    sim_type = serializers.CharField(source="sim_type_key", read_only=True)

    class Meta:
        model = Sim
        fields = [
            "iccid", "msisdn", "serial_number",
            "type_of_sim", "sim_type", "provisioning_status",
        ]
        read_only_fields = fields


class OrderItemSerializer(serializers.Serializer):
    """One checkout line — a SIM plan."""
    id = serializers.CharField(required=False, allow_blank=True)
    cartKey = serializers.CharField(required=False, allow_blank=True)
    name = serializers.CharField(required=False, allow_blank=True)
    quantity = serializers.IntegerField(min_value=1, default=1)
    simType = serializers.ChoiceField(choices=["esim", "psim"])
    transatelID = serializers.CharField()
    duration = serializers.IntegerField(required=False, allow_null=True)
    dataAllowance = serializers.CharField(required=False, allow_blank=True)


class SubscriberInfoSerializer(serializers.Serializer):
    """Contact details pushed to Transatel's /contact-info after activation.

    Normalised, snake_cased shape that maps 1:1 to the plugin's
    ``updateSubscriberContactN`` payload. Everything is optional so a partial
    address still activates; blanks are left to Transatel's own defaults.
    """
    title = serializers.CharField(required=False, allow_blank=True)
    first_name = serializers.CharField(required=False, allow_blank=True)
    last_name = serializers.CharField(required=False, allow_blank=True)
    date_of_birth = serializers.CharField(required=False, allow_blank=True)
    address = serializers.CharField(required=False, allow_blank=True)
    zip_code = serializers.CharField(required=False, allow_blank=True)
    city = serializers.CharField(required=False, allow_blank=True)
    country = serializers.CharField(required=False, allow_blank=True)  # ISO alpha-3, e.g. "GBR"
    point_of_sale = serializers.CharField(required=False, allow_blank=True)
    email = serializers.EmailField(required=False, allow_blank=True)


class AddressSerializer(serializers.Serializer):
    """Raw checkout billing/shipping address (camelCase from the storefront).

    Only used as a fallback when the client doesn't send a normalised
    ``subscriber`` block — the view derives contact-info from it.
    """
    firstName = serializers.CharField(required=False, allow_blank=True)
    lastName = serializers.CharField(required=False, allow_blank=True)
    companyName = serializers.CharField(required=False, allow_blank=True)
    region = serializers.CharField(required=False, allow_blank=True)
    state = serializers.CharField(required=False, allow_blank=True)
    city = serializers.CharField(required=False, allow_blank=True)
    street = serializers.CharField(required=False, allow_blank=True)
    houseNumber = serializers.CharField(required=False, allow_blank=True)
    zip = serializers.CharField(required=False, allow_blank=True)
    phone = serializers.CharField(required=False, allow_blank=True)
    email = serializers.EmailField(required=False, allow_blank=True)


class SimOrderSerializer(serializers.Serializer):
    """Payload the checkout posts to place a SIM order."""
    email = serializers.EmailField(required=False, allow_blank=True)
    user_id = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    order_reference = serializers.CharField(required=False, allow_blank=True)
    country_code = serializers.CharField(required=False, allow_blank=True)
    items = OrderItemSerializer(many=True)

    # Contact info for /contact-info. Send EITHER a normalised `subscriber`
    # block, OR the raw `billing` address and let the view normalise it.
    subscriber = SubscriberInfoSerializer(required=False)
    billing = AddressSerializer(required=False)


class ReserveSerializer(serializers.Serializer):
    simType = serializers.ChoiceField(choices=["esim", "psim"])
    quantity = serializers.IntegerField(min_value=1, default=1)
    cart_key = serializers.CharField()
    session_id = serializers.CharField()


class ReleaseSerializer(serializers.Serializer):
    cart_key = serializers.CharField()


REDACTED_ESIM_FIELDS = {
    # Kept as keys so existing pages don't break; never filled any more
    # (CTO Directive 28 Nov 2026, R1). See apps/sims/credentials.py.
    "esim_qr_image_url": None,
    "esim_qr_value": "",
    "esim_activation_code": "",
    "esim_smdp_address": "",
}


class OrderSimSerializer(serializers.ModelSerializer):
    """One SIM within an order, for the order-detail / order-section view.

    No installable eSIM credentials and no full identifiers: ICCID and MSISDN
    are masked, the QR / LPA / activation-code fields are always empty, and
    `esim_ready` says whether installation details were issued.
    """

    sim_type = serializers.CharField(source="sim_type_key", read_only=True)
    iccid = serializers.SerializerMethodField()
    msisdn = serializers.SerializerMethodField()
    esim_ready = serializers.SerializerMethodField()
    credential_delivery = serializers.SerializerMethodField()

    class Meta:
        model = Sim
        fields = [
            "iccid", "msisdn", "sim_type", "provisioning_status",
            "inventory", "activated_at", "esim_qr_status", "esim_qr_emailed",
            "esim_ready", "credential_delivery",
        ]
        read_only_fields = fields

    def get_iccid(self, sim: Sim) -> str:
        return mask_iccid(sim.iccid)

    def get_msisdn(self, sim: Sim) -> str:
        return mask_msisdn(sim.msisdn)

    def get_esim_ready(self, sim: Sim) -> bool:
        return bool(sim.is_esim and sim.esim_qr_value)

    def get_credential_delivery(self, sim: Sim) -> str | None:
        return DELIVERY_MESSAGE if sim.is_esim else None

    def to_representation(self, sim):
        data = super().to_representation(sim)
        data.update(REDACTED_ESIM_FIELDS)
        return data


class OrderDetailSerializer(serializers.ModelSerializer):
    """An order plus its assigned SIMs — what an 'order section' page needs.

    Customer-facing (owner only): the raw `assigned` snapshot and `errors`
    (full identifiers, Transatel internals) are no longer returned.
    """

    sims = serializers.SerializerMethodField()

    class Meta:
        model = Order
        fields = [
            "order_reference", "email", "billing_email", "country_code",
            "status", "created_at", "updated_at", "sims",
        ]
        read_only_fields = fields

    def get_sims(self, order: Order) -> list[dict]:
        """One entry per SIM actually activated for this order.

        Sourced from `order.assigned` — the snapshot written once, at the
        moment each SIM was successfully activated — NOT a live
        `Sim.objects.filter(order_reference=...)` lookup. `Sim.order_reference`
        is a plain mutable field: it's cleared back to "" if that SIM's
        activation failed and it was returned to stock, and it gets
        overwritten if the same ICCID is later reserved by a *different*
        order. Either way a live lookup can silently drop a SIM that really
        was part of this order (this is why a 2-SIM order could show only 1).
        `assigned` never changes after the order completes, so it's the
        reliable source for "how many SIMs did this order get".
        """
        assigned = order.assigned or []
        iccids = [a.get("iccid") for a in assigned if a.get("iccid")]
        sims_by_iccid = {s.iccid: s for s in Sim.objects.filter(iccid__in=iccids)}

        lines = []
        for a in assigned:
            iccid = a.get("iccid")
            sim = sims_by_iccid.get(iccid)
            if sim:
                # Live row still exists — use it for current status + QR.
                line = OrderSimSerializer(sim, context=self.context).data
            else:
                # Sim row missing (e.g. re-imported/deleted since) — fall
                # back to the order-time snapshot alone so the line still
                # appears, just without live status or a QR image.
                line = {
                    "iccid": mask_iccid(iccid),
                    "msisdn": mask_msisdn(a.get("msisdn")),
                    "sim_type": a.get("sim_type"),
                    "provisioning_status": None,
                    "inventory": None,
                    "activated_at": None,
                    "esim_qr_status": "",
                    "esim_qr_emailed": False,
                    "esim_ready": False,
                    "credential_delivery": DELIVERY_MESSAGE if a.get("sim_type") == "esim" else None,
                    **REDACTED_ESIM_FIELDS,
                }
            line["transatelID"] = a.get("transatelID")
            lines.append(line)
        return lines


class CustomerOrderSerializer(serializers.ModelSerializer):
    """A logged-in customer's view of one of their own orders.

    Backs GET /api/v1/sims/my-orders/ (the dashboard's SIM order history).
    Unlike `OrderDetailSerializer` this is customer-facing, so it exposes only
    what the customer needs: no `errors` / `payload` / raw `assigned` (Transatel
    internals), and none of the park export's wholesale fields (rate plan,
    customer account, IMSI, …). SIMs are sourced from the `assigned` snapshot
    for the same reason `OrderDetailSerializer.get_sims` explains.
    """

    status_label = serializers.CharField(source="get_status_display", read_only=True)
    placed_at = serializers.DateTimeField(source="created_at", read_only=True)
    items = serializers.SerializerMethodField()
    sims = serializers.SerializerMethodField()

    class Meta:
        model = Order
        fields = ["order_reference", "status", "status_label", "placed_at", "items", "sims"]
        read_only_fields = fields

    def get_items(self, order: Order) -> list[dict]:
        """The plan lines the customer bought, from the checkout payload."""
        payload = order.payload if isinstance(order.payload, dict) else {}
        items = payload.get("items")
        if not isinstance(items, list):
            return []
        return [
            {
                "name": item.get("name") or "",
                "sim_type": item.get("simType") or "",
                "quantity": item.get("quantity") or 1,
                "data_allowance": item.get("dataAllowance") or "",
                "duration": item.get("duration"),
            }
            for item in items
            if isinstance(item, dict)
        ]

    def get_sims(self, order: Order) -> list[dict]:
        assigned = [a for a in (order.assigned or []) if isinstance(a, dict)]
        iccids = [a.get("iccid") for a in assigned if a.get("iccid")]
        sims_by_iccid = {s.iccid: s for s in Sim.objects.filter(iccid__in=iccids)}

        lines = []
        for a in assigned:
            sim = sims_by_iccid.get(a.get("iccid"))
            if sim:
                lines.append(self._sim_line(order, sim))
            else:
                # Sim row missing (re-imported/deleted since) — fall back to
                # the order-time snapshot so the line still appears.
                lines.append({
                    "iccid": mask_iccid(a.get("iccid")),
                    "msisdn": mask_msisdn(a.get("msisdn")),
                    "sim_type": a.get("sim_type") or "",
                    "network_status": "",
                    "activated_at": None,
                    "first_activation_date": None,
                    "last_action_date": None,
                    "esim": None,
                    "events": [{"type": "ordered", "label": "Order placed", "at": order.created_at}],
                })
        return lines

    def _sim_line(self, order: Order, sim: Sim) -> dict:
        return {
            "iccid": mask_iccid(sim.iccid),
            "msisdn": mask_msisdn(sim.msisdn),
            "sim_type": sim.sim_type_key,
            "network_status": sim.provisioning_status,
            "activated_at": sim.activated_at,
            "first_activation_date": sim.first_activation_date,
            "last_action_date": sim.last_action_date,
            "esim": self._esim_block(sim),
            "events": self._events(order, sim),
        }

    def _esim_block(self, sim: Sim) -> dict | None:
        """Whether the eSIM's installation details were issued; None for physical SIMs.

        The details themselves are never returned here (CTO Directive
        28 Nov 2026, R1); the keys stay, empty, so existing pages don't break.
        """
        if not sim.is_esim:
            return None
        return {
            "ready": bool(sim.esim_qr_value),
            "qr_image_url": None,
            "lpa": "",
            "smdp_address": "",
            "activation_code": "",
            "status": sim.esim_qr_status,
            "credential_delivery": DELIVERY_MESSAGE,
        }

    @staticmethod
    def _events(order: Order, sim: Sim) -> list[dict]:
        """Confirmed history events, oldest first — only timestamps we hold."""
        events = [{"type": "ordered", "label": "Order placed", "at": order.created_at}]

        activated = sim.activated_at or sim.first_activation_date
        if activated:
            events.append({"type": "activated", "label": "SIM activated", "at": activated})

        if sim.is_esim and sim.esim_qr_value and sim.esim_qr_fetched_at:
            if sim.esim_qr_emailed:
                events.append({"type": "qr_sent", "label": "eSIM QR code emailed",
                               "at": sim.esim_qr_fetched_at})
            else:
                events.append({"type": "qr_ready", "label": "eSIM QR code ready",
                               "at": sim.esim_qr_fetched_at})

        if sim.last_action_date and sim.last_action_date != activated:
            events.append({"type": "last_update", "label": "Last SIM update",
                           "at": sim.last_action_date})

        events.sort(key=lambda e: e["at"])
        return events