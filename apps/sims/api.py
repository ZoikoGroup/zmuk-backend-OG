"""SIM ordering API.

Endpoints (see urls.py):

    GET  /api/v1/sims/availability/?sim_type=esim   → { esim: N, psim: M }
    POST /api/v1/sims/reserve/                       → place a cart hold
    POST /api/v1/sims/release/                       → release a cart hold
    POST /api/v1/sims/sim-orders/                    → reserve + activate SIMs (staff only)

Paid checkouts are fulfilled by the server itself (apps.orders.sim_fulfilment),
which runs the same flow as the last endpoint (apps.sims.fulfilment): reserve a
SIM per line, stamp the order reference, then run the subscriber flow against
the Transatel API —
    check status by SIM serial → activate (or /modify) with the plan's
    `transatelID` as the package code → push the customer's contact info from
    the billing address to /contact-info.
"""

from __future__ import annotations

import logging

from rest_framework import status
from rest_framework.permissions import IsAdminUser, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from . import reservations
from .credentials import orders_owned_by
from .fulfilment import place_sim_order
from .models import Order
from .serializers import (
    CustomerOrderSerializer,
    LatestAvailableSimSerializer,
    OrderDetailSerializer,
    ReleaseSerializer,
    ReserveSerializer,
    SimOrderSerializer,
)

logger = logging.getLogger("apps.sims")


class AvailabilityView(APIView):
    """How many SIMs are sellable right now, per delivery type."""

    def get(self, request):
        sim_type = request.query_params.get("sim_type")
        if sim_type in ("esim", "psim"):
            return Response({sim_type: reservations.count_available(sim_type)})
        return Response({
            "esim": reservations.count_available("esim"),
            "psim": reservations.count_available("psim"),
        })


class LatestAvailableIccidView(APIView):
    """Latest available SIM info, by requested quantity per delivery type.

    GET or POST /api/v1/sim/sims/availability/latest/

    Ask for however many of each type the cart needs and get back that many of
    the most recently imported sellable SIMs of that type. Read-only — it does
    NOT reserve anything; call `ReserveView`/`SimOrderView` to actually hold or
    assign SIMs before checkout, since availability can change between requests.

    Counts may be sent as query params or a JSON body:
        ?esim=1&psim=2            or        { "esim": 1, "psim": 2 }

    Type mapping (park export `type_of_sim`):
        esim → eUICC (embedded)             psim → UICC (physical)

    Response (200):
        {
          "success": true,                       # true only if fully satisfied
          "requested":  { "esim": 1, "psim": 2 },
          "returned":   { "esim": 1, "psim": 2 },
          "shortfall":  { "esim": 0, "psim": 0 },
          "sufficient": true,
          "sims": {
            "esim": [ { "iccid", "msisdn", "serial_number",
                        "type_of_sim", "sim_type", "provisioning_status" } ],
            "psim": [ { ... }, { ... } ]
          }
        }

    With no counts supplied, falls back to the original behaviour: a single
    latest available SIM of any type —
        200 { "success": true, "iccid": ..., "msisdn": ..., ... }
        404 { "success": false, "message": "No available SIMs in stock." }
    """

    def get(self, request):
        return self._respond(self._counts_from(request.query_params))

    def post(self, request):
        return self._respond(self._counts_from(request.data))

    @staticmethod
    def _counts_from(source) -> dict:
        """Read non-negative esim/psim integers from a query-dict or JSON body."""
        def n(key):
            try:
                return max(0, int(source.get(key, 0) or 0))
            except (TypeError, ValueError):
                return 0
        return {"esim": n("esim"), "psim": n("psim")}

    def _respond(self, requested: dict):
        # No counts → legacy single-SIM lookup (any delivery type).
        if requested["esim"] == 0 and requested["psim"] == 0:
            sim = reservations.latest_available_sim()
            if sim is None:
                return Response(
                    {"success": False, "message": "No available SIMs in stock."},
                    status=status.HTTP_404_NOT_FOUND,
                )
            return Response({"success": True, **LatestAvailableSimSerializer(sim).data})

        sims, returned, shortfall = {}, {}, {}
        for sim_type in ("esim", "psim"):
            want = requested[sim_type]
            found = reservations.latest_available_sims(sim_type, want)
            sims[sim_type] = LatestAvailableSimSerializer(found, many=True).data
            returned[sim_type] = len(found)
            shortfall[sim_type] = max(0, want - len(found))

        sufficient = shortfall["esim"] == 0 and shortfall["psim"] == 0
        return Response({
            "success": sufficient,
            "requested": requested,
            "returned": returned,
            "shortfall": shortfall,
            "sufficient": sufficient,
            "sims": sims,
        })


class ReserveView(APIView):
    def post(self, request):
        s = ReserveSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        d = s.validated_data
        try:
            sim_ids = reservations.reserve_sims(
                d["simType"], d["quantity"], d["cart_key"], d["session_id"]
            )
        except reservations.InsufficientInventory as exc:
            return Response(
                {"success": False, "message": str(exc),
                 "requested": exc.requested, "available": exc.found},
                status=status.HTTP_409_CONFLICT,
            )
        return Response({"success": True, "reserved": sim_ids})


class ReleaseView(APIView):
    def post(self, request):
        s = ReleaseSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        released = reservations.release_cart(s.validated_data["cart_key"])
        return Response({"success": True, "released": released})


class SimOrderView(APIView):
    """Reserve, assign, and activate SIMs for an order (staff only).

    POST /api/v1/sims/sim-orders/

    Paid website checkouts no longer need this endpoint: the server places the
    SIM order itself once Stripe confirms the payment
    (`apps.orders.sim_fulfilment`). It stays for staff — manual recovery of an
    order — and is closed to everyone else, since it activates live SIMs and
    has no link to a payment.

    Flow per line item (see `apps.sims.fulfilment.place_sim_order`):

        1. reserve `quantity` SIMs of the line's `simType` from inventory;
        2. assign them to `order_reference` (PENDING → RESERVED);
        3. for each SIM: check the subscriber status by serial, activate the
           SIM (or /modify if already active) attaching the plan by its
           `transatelID`, then push the customer's contact info to /contact-info.
    """

    permission_classes = [IsAdminUser]

    def post(self, request):
        s = SimOrderSerializer(data=request.data)
        s.is_valid(raise_exception=True)

        result = place_sim_order(s.validated_data, payload=request.data)

        if result.blocked:
            return Response(
                {"success": False, "code": "SUPPLIER_WRITES_OFF", "message": result.blocked},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        if result.not_configured:
            return Response(
                {"success": False, "message": result.not_configured},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        if not result.assigned:
            return Response(
                {"success": False,
                 "message": result.errors[0] if result.errors else "No SIMs could be assigned.",
                 "errors": result.errors},
                status=status.HTTP_409_CONFLICT,
            )

        return Response({
            "success": True,
            "order_reference": result.order_reference,
            "assigned": result.assigned,
            "errors": result.errors,  # partial failures, if any
        })


class OrderDetailView(APIView):
    """GET /api/v1/sims/orders/<order_reference>/  → one of the caller's orders.

    CTO Directive 28 Nov 2026 (R1, U2): login required and the order must
    belong to the logged-in account (`credentials.orders_owned_by`). Anyone
    else gets 404, so the reference alone reveals nothing. No eSIM
    credentials or full identifiers are returned.
    """

    permission_classes = [IsAuthenticated]

    def get(self, request, order_reference):
        order = orders_owned_by(request.user, Order.objects.filter(order_reference=order_reference)).first()
        if not order:
            return Response(
                {"success": False, "message": "Order not found."},
                status=status.HTTP_404_NOT_FOUND,
            )
        data = OrderDetailSerializer(order, context={"request": request}).data
        response = Response({"success": True, "order": data})
        response["Cache-Control"] = "no-store"
        return response


class OrdersByUserView(APIView):
    """POST /api/v1/sims/orders/by-user/  → the logged-in customer's own orders.

    CTO Directive 28 Nov 2026 (R1, U1): login required. Any `email` /
    `logged_user` in the body is ignored — an email address never proves
    ownership — and the customer comes from the token. Kept at the same path
    so the storefront keeps working once it sends the account token.
    """

    permission_classes = [IsAuthenticated]
    MAX_ORDERS = 50

    def post(self, request):
        orders = orders_owned_by(request.user, Order.objects.all()).order_by("-created_at")[: self.MAX_ORDERS]
        data = OrderDetailSerializer(orders, many=True, context={"request": request}).data
        response = Response({"success": True, "orders": data})
        response["Cache-Control"] = "no-store"
        return response


class MyOrdersView(APIView):
    """GET /api/v1/sims/my-orders/  → the logged-in customer's SIM orders.

    Feeds the dashboard's SIM order history. Requires the account token
    (`Authorization: Token <key>`); the customer is taken from the token, never
    from the request, so nobody can read someone else's orders. Orders are
    matched on the account email against the order's email or billing email,
    most recent first, capped at `MAX_ORDERS`.
    """

    permission_classes = [IsAuthenticated]
    MAX_ORDERS = 50

    def get(self, request):
        orders = orders_owned_by(request.user, Order.objects.all()).order_by("-created_at")[: self.MAX_ORDERS]
        data = CustomerOrderSerializer(orders, many=True, context={"request": request}).data
        response = Response({"success": True, "count": len(data), "orders": data})
        response["Cache-Control"] = "no-store"
        return response