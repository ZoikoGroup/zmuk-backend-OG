"""Live Transatel API lookup views.

These views call the REAL Transatel API directly — no local DB involved.
They use the existing ``apps.sims.transatel.client.APIClient`` which handles
OAuth token management (auto-refresh on 401) using your credentials.

Mounted at:  /api/v1/transatel/...

Scopes exercised:
    SEARCH-SIM_SIM_READ / SEARCH_SIM_READ  → search SIMs
    CONNECTIVITY_MANAGEMENT_READ            → get subscriber
    CONNECTIVITY_MANAGEMENT_WRITE           → reactivate / suspend
    SIMS_ESIM_READ                          → eSIM details
    NETWORK-USAGE_CDR_READ                  → CDR / usage
    LINE_CONNECTIVITY_REFRESH_WRITE         → refresh connectivity
    USER_READ                               → current user / account info
    NETWORK-SMS_SMS_READ                    → read SMS
    NETWORK-SMS_SMS_WRITE                   → send SMS
    WEBHOOKS_WRITE                          → manage webhooks
"""

from __future__ import annotations

import logging

from django.conf import settings
from rest_framework import status
from rest_framework.permissions import AllowAny, IsAdminUser
from rest_framework.throttling import AnonRateThrottle


class TransatelAdminThrottle(AnonRateThrottle):
    """Rate limit for admin Transatel endpoints to protect API quota."""
    rate = '30/minute'

from rest_framework.response import Response
from rest_framework.views import APIView

from apps.sims.models import Sim, SimNetworkAction
from apps.sims.transatel.client import APIClient
from apps.sims.transatel.exceptions import TransatelAPIError

logger = logging.getLogger("apps.sims.transatel")


def _get_client() -> APIClient:
    return APIClient()


def _error(msg, code=500, detail=None):
    payload = {"success": False, "message": msg}
    if detail:
        payload["detail"] = detail
    return Response(payload, status=code)


def _api_call(method, endpoint, params=None, data=None):
    """Run a call and return (success_bool, response_dict, http_status)."""
    client = _get_client()
    try:
        if method == "GET":
            result = client.get(endpoint, params=params)
        elif method == "POST":
            result = client.post(endpoint, data=data)
        elif method == "PUT":
            result = client.put(endpoint, data=data)
        elif method == "PATCH":
            result = client.patch(endpoint, data=data)
        elif method == "DELETE":
            result = client.delete(endpoint)
        else:
            return False, {"error": f"Unknown method {method}"}, 400

        return result.get("success", False), result.get("data", result), result.get("status_code", 200)
    except TransatelAPIError as exc:
        logger.exception("Transatel API error: %s", exc)
        return False, {"error": str(exc)}, 502


# ═════════════════════════════════════════════════════════════════════════════
# PHONE → ICCID RESOLVER (local DB, then calls Transatel with the ICCID)
# ═════════════════════════════════════════════════════════════════════════════

class LiveLookupByPhoneView(APIView):
    """GET /api/v1/transatel/lookup-phone/<msisdn>/

    The one everyone wants: enter a phone number, get the REAL Transatel data.

    How it works:
      1. Finds the ICCID from your local sims_sim table (phone → ICCID mapping)
      2. Calls Transatel GET /subscribers/sim-serial/{ICCID} with the real ICCID
      3. Returns the LIVE subscriber data straight from Transatel

    This is NOT a local DB lookup — step 1 is local, but step 2 is a real
    network call to api.transatel.com.
    """
    permission_classes = [IsAdminUser]
    throttle_classes = [TransatelAdminThrottle]

    def get(self, request, msisdn):
        msisdn = msisdn.strip()

        # Build all format variants just like the recharge validate-phone does
        digits = msisdn.lstrip("+")
        variants = {msisdn, digits}
        if digits.startswith("44"):
            local = digits[2:]
            variants.update({f"+44{local}", f"44{local}", f"0{local}", local})
        elif digits.startswith("0"):
            bare = digits[1:]
            variants.update({f"+44{bare}", f"44{bare}", digits, bare})
        else:
            variants.update({f"+44{digits}", f"44{digits}", f"0{digits}"})

        sim = Sim.objects.filter(msisdn__in=variants).first()
        if not sim:
            return _error(
                f"Phone number {msisdn} not found in local SIM inventory. "
                f"Import your Transatel SIM park export first.",
                code=404,
            )

        iccid = sim.serial_number or sim.iccid
        if not iccid:
            return _error(
                f"SIM found for {msisdn} but has no ICCID/serial stored locally.",
                code=422,
            )

        # Now call the REAL Transatel API
        endpoint = f"/connectivity-management/subscribers/api/subscribers/sim-serial/{iccid}"
        ok, data, api_status = _api_call("GET", endpoint)

        return Response({
            "success": ok,
            "source": "transatel_live",
            "local_sim": {
                "msisdn": sim.msisdn,
                "serial_number": sim.serial_number,
                "iccid": sim.iccid,
                "local_status": sim.provisioning_status,
            },
            "transatel_response": data,
            "transatel_http_status": api_status,
        }, status=200 if ok else api_status)


# ═════════════════════════════════════════════════════════════════════════════
# SCOPE: CONNECTIVITY_MANAGEMENT_READ — Subscriber lookup by ICCID
# ═════════════════════════════════════════════════════════════════════════════

class SubscriberBySerialView(APIView):
    """GET /api/v1/transatel/subscriber/<iccid>/

    Calls: GET /connectivity-management/subscribers/api/subscribers/sim-serial/{iccid}

    Returns the LIVE subscriber record: connectivity status, MSISDN,
    active plan, data usage, account metadata.
    """
    permission_classes = [IsAdminUser]
    throttle_classes = [TransatelAdminThrottle]

    def get(self, request, iccid):
        endpoint = f"/connectivity-management/subscribers/api/subscribers/sim-serial/{iccid}"
        ok, data, api_status = _api_call("GET", endpoint)
        return Response({"success": ok, "data": data}, status=200 if ok else api_status)


# ═════════════════════════════════════════════════════════════════════════════
# SCOPE: SIMS_ESIM_READ — eSIM details by ICCID
# ═════════════════════════════════════════════════════════════════════════════

class EsimBySerialView(APIView):
    """GET /api/v1/transatel/esim/<iccid>/?history=true

    Calls: GET /sim-management/sims/api/esims/sim-serial/{iccid}?history=true

    Returns eSIM profile details and optionally the full status-change history.
    """
    permission_classes = [IsAdminUser]
    throttle_classes = [TransatelAdminThrottle]

    def get(self, request, iccid):
        history = request.query_params.get("history", "true").lower() == "true"
        endpoint = f"/sim-management/sims/api/esims/sim-serial/{iccid}"
        params = {"history": "true"} if history else None
        ok, data, api_status = _api_call("GET", endpoint, params=params)
        return Response({"success": ok, "data": data}, status=200 if ok else api_status)


# ═════════════════════════════════════════════════════════════════════════════
# SCOPE: SEARCH-SIM_SIM_READ / SEARCH_SIM_READ — Search SIMs
# ═════════════════════════════════════════════════════════════════════════════

class SearchSimsView(APIView):
    """GET /api/v1/transatel/search-sims/?status=available&limit=10

    Calls: GET /sim-management/sims/api/sims (or similar search endpoint)

    Searches the SIM inventory on Transatel's side. Pass query params through.
    """
    permission_classes = [IsAdminUser]
    throttle_classes = [TransatelAdminThrottle]

    def get(self, request):
        endpoint = "/sim-management/sims/api/sims"
        params = dict(request.query_params)
        # Flatten single-value lists from QueryDict
        params = {k: v[0] if isinstance(v, list) and len(v) == 1 else v for k, v in params.items()}
        ok, data, api_status = _api_call("GET", endpoint, params=params)
        return Response({"success": ok, "data": data}, status=200 if ok else api_status)


# ═════════════════════════════════════════════════════════════════════════════
# SCOPE: CONNECTIVITY_MANAGEMENT_WRITE — Reactivate / suspend SIM (staff)
# CT-004 G8 / F3: each action needs its own permission, a reason and a ticket
# reference, and every request is recorded (SimNetworkAction), refused ones
# included. A reactivation is refused while the SIM is on a security hold.
# ═════════════════════════════════════════════════════════════════════════════

MIN_REASON_LENGTH = 10


class _HasSimPermission(IsAdminUser):
    """Staff AND the action's own permission (set as `required_permission`)."""

    def has_permission(self, request, view):
        return super().has_permission(request, view) and request.user.has_perm(view.required_permission)


def _mask(iccid):
    iccid = str(iccid or "")
    return iccid if len(iccid) < 8 else f"{iccid[:4]}{'*' * (len(iccid) - 8)}{iccid[-4:]}"


class _SimNetworkActionView(APIView):
    permission_classes = [_HasSimPermission]
    throttle_classes = [TransatelAdminThrottle]
    network_action = ""
    required_permission = ""

    def _blockers(self, iccid, sim):
        return []

    def _call(self, iccid, request):
        raise NotImplementedError

    def post(self, request, iccid):
        reason = str(request.data.get("reason", "") or "").strip()
        ticket = str(request.data.get("ticket_reference", "") or "").strip()
        problems = {}
        if len(reason) < MIN_REASON_LENGTH:
            problems["reason"] = f"Give a reason of at least {MIN_REASON_LENGTH} characters."
        if not ticket:
            problems["ticket_reference"] = "Give the ticket reference."
        if problems:
            return Response({"success": False, "code": "DETAILS_REQUIRED", "errors": problems}, status=400)

        sim = Sim.objects.filter(iccid=iccid).first() or Sim.objects.filter(serial_number=iccid).first()
        record = {
            "action": self.network_action, "sim": sim, "iccid_masked": _mask(iccid),
            "requested_by": request.user, "requested_by_name": request.user.get_username(),
            "reason": reason, "ticket_reference": ticket[:100],
        }

        blockers = self._blockers(iccid, sim)
        if blockers:
            SimNetworkAction.objects.create(**record, outcome=SimNetworkAction.Outcome.REFUSED, blockers=blockers)
            logger.warning("Refused staff %s of %s by %s: %s", self.network_action, _mask(iccid),
                           request.user.get_username(), ", ".join(blockers))
            if blockers == ["SIM_NOT_RECOGNISED"]:
                return Response({
                    "success": False, "code": "SIM_NOT_RECOGNISED", "blockers": blockers,
                    "message": "We hold no SIM with this ICCID / serial, so we can't check it isn't on a "
                               "security hold. Use the ICCID exactly as stored on the SIM record.",
                }, status=409)
            return Response({
                "success": False, "code": "SECURITY_HOLD", "blockers": blockers,
                "message": "This SIM is on a security hold (lost / stolen incident open, or the SIM was "
                           "replaced). It can't be reactivated here; use the incident restore process.",
            }, status=409)

        try:
            ok, data, api_status = self._call(iccid, request)
        except Exception as exc:  # timeout / config / client error: the network may have changed anyway
            SimNetworkAction.objects.create(**record, outcome=SimNetworkAction.Outcome.FAILED,
                                            blockers=[f"ERROR: {type(exc).__name__}"])
            logger.exception("Staff %s of %s failed", self.network_action, _mask(iccid))
            return Response({"success": False, "code": "SUPPLIER_ERROR",
                             "message": "The supplier call failed; check the SIM in Auriga before retrying."},
                            status=502)
        SimNetworkAction.objects.create(
            **record, outcome=SimNetworkAction.Outcome.SENT if ok else SimNetworkAction.Outcome.FAILED,
            supplier_http_status=api_status,
        )
        return Response({"success": ok, "data": data}, status=200 if ok else api_status)


class ReactivateSimView(_SimNetworkActionView):
    """POST /api/v1/transatel/reactivate/<iccid>/

    Calls: POST /connectivity-management/subscribers/api/subscribers/sim-serial/{iccid}/reactivate
    Body: {"reason": "...", "ticket_reference": "...", "ratePlan": optional}

    ⚠️ THIS ACTUALLY CHANGES THE SIM ON THE LIVE NETWORK.
    Needs sims.reactivate_sim_on_network. Refused (409 SECURITY_HOLD) while
    the SIM is on a security hold; there is no override. Refused (409
    SIM_NOT_RECOGNISED) for an ICCID / serial we hold no SIM for, because it
    can't be checked.
    """
    network_action = SimNetworkAction.Action.REACTIVATE
    required_permission = "sims.reactivate_sim_on_network"

    def _blockers(self, iccid, sim):
        from apps.sim_change.services.incidents import reactivation_blockers

        if sim is None:  # fail closed: an identifier we can't match can't be checked
            return ["SIM_NOT_RECOGNISED"]
        found = reactivation_blockers(sim_serial=sim.iccid, msisdn=sim.msisdn)
        if sim.serial_number and sim.serial_number != sim.iccid:
            found += [r for r in reactivation_blockers(sim_serial=sim.serial_number) if r not in found]
        return found

    def _call(self, iccid, request):
        rate_plan = request.data.get(
            "ratePlan",
            getattr(settings, "TRANSATEL", {}).get("RATE_PLAN", "MVNA Wholesale PAYM 7"),
        )
        endpoint = f"/connectivity-management/subscribers/api/subscribers/sim-serial/{iccid}/reactivate"
        return _api_call("POST", endpoint, data={"ratePlan": rate_plan})


class SuspendSimView(_SimNetworkActionView):
    """POST /api/v1/transatel/suspend/<iccid>/

    Calls: POST /connectivity-management/subscribers/api/subscribers/sim-serial/{iccid}/suspend
    Body: {"reason": "...", "ticket_reference": "..."}

    ⚠️ THIS ACTUALLY SUSPENDS THE SIM ON THE LIVE NETWORK.
    Needs sims.suspend_sim_on_network.
    """
    network_action = SimNetworkAction.Action.SUSPEND
    required_permission = "sims.suspend_sim_on_network"

    def _call(self, iccid, request):
        endpoint = f"/connectivity-management/subscribers/api/subscribers/sim-serial/{iccid}/suspend"
        body = {k: v for k, v in request.data.items() if k not in ("reason", "ticket_reference")}
        return _api_call("POST", endpoint, data=body)


# ═════════════════════════════════════════════════════════════════════════════
# SCOPE: LINE_CONNECTIVITY_REFRESH_WRITE — Refresh connectivity
# ═════════════════════════════════════════════════════════════════════════════

class RefreshConnectivityView(APIView):
    """POST /api/v1/transatel/refresh-connectivity/<iccid>/

    Calls: POST /connectivity-management/subscribers/api/subscribers/sim-serial/{iccid}/refresh
    """
    permission_classes = [IsAdminUser]
    throttle_classes = [TransatelAdminThrottle]

    def post(self, request, iccid):
        endpoint = f"/connectivity-management/subscribers/api/subscribers/sim-serial/{iccid}/refresh"
        ok, data, api_status = _api_call("POST", endpoint, data=request.data or {})
        return Response({"success": ok, "data": data}, status=200 if ok else api_status)


# ═════════════════════════════════════════════════════════════════════════════
# SCOPE: NETWORK-USAGE_CDR_READ — CDR / usage data
# ═════════════════════════════════════════════════════════════════════════════

class UsageCdrView(APIView):
    """GET /api/v1/transatel/usage/<iccid>/?from=2026-01-01&to=2026-09-16

    Calls: GET /network-usage/cdrs/api/subscribers/sim-serial/{iccid}/cdrs

    Returns call detail records / data usage for the SIM.
    """
    permission_classes = [IsAdminUser]
    throttle_classes = [TransatelAdminThrottle]

    def get(self, request, iccid):
        endpoint = f"/network-usage/cdrs/api/subscribers/sim-serial/{iccid}/cdrs"
        params = dict(request.query_params)
        params = {k: v[0] if isinstance(v, list) and len(v) == 1 else v for k, v in params.items()}
        ok, data, api_status = _api_call("GET", endpoint, params=params)
        return Response({"success": ok, "data": data}, status=200 if ok else api_status)


# ═════════════════════════════════════════════════════════════════════════════
# SCOPE: NETWORK-SMS_SMS_READ — Read SMS
# ═════════════════════════════════════════════════════════════════════════════

class ReadSmsView(APIView):
    """GET /api/v1/transatel/sms/<iccid>/

    Calls: GET /network-sms/sms/api/subscribers/sim-serial/{iccid}/sms
    """
    permission_classes = [IsAdminUser]
    throttle_classes = [TransatelAdminThrottle]

    def get(self, request, iccid):
        endpoint = f"/network-sms/sms/api/subscribers/sim-serial/{iccid}/sms"
        params = dict(request.query_params)
        params = {k: v[0] if isinstance(v, list) and len(v) == 1 else v for k, v in params.items()}
        ok, data, api_status = _api_call("GET", endpoint, params=params)
        return Response({"success": ok, "data": data}, status=200 if ok else api_status)


# ═════════════════════════════════════════════════════════════════════════════
# SCOPE: NETWORK-SMS_SMS_WRITE — Send SMS
# ═════════════════════════════════════════════════════════════════════════════

class SendSmsView(APIView):
    """POST /api/v1/transatel/sms/<iccid>/send/

    Calls: POST /network-sms/sms/api/subscribers/sim-serial/{iccid}/sms
    Body: { "to": "+44...", "message": "Hello" }
    """
    permission_classes = [IsAdminUser]
    throttle_classes = [TransatelAdminThrottle]

    def post(self, request, iccid):
        endpoint = f"/network-sms/sms/api/subscribers/sim-serial/{iccid}/sms"
        ok, data, api_status = _api_call("POST", endpoint, data=request.data)
        return Response({"success": ok, "data": data}, status=200 if ok else api_status)


# ═════════════════════════════════════════════════════════════════════════════
# SCOPE: USER_READ — Current account / user info
# ═════════════════════════════════════════════════════════════════════════════

class AccountInfoView(APIView):
    """GET /api/v1/transatel/account/

    Calls: GET /user-management/users/api/users/me (or similar)

    Returns info about the authenticated API user (zoiko.mobile).
    """
    permission_classes = [IsAdminUser]
    throttle_classes = [TransatelAdminThrottle]

    def get(self, request):
        endpoint = "/user-management/users/api/users/me"
        ok, data, api_status = _api_call("GET", endpoint)
        return Response({"success": ok, "data": data}, status=200 if ok else api_status)


# ═════════════════════════════════════════════════════════════════════════════
# SCOPE: WEBHOOKS_WRITE — Manage webhooks
# ═════════════════════════════════════════════════════════════════════════════

class ListWebhooksView(APIView):
    """GET /api/v1/transatel/webhooks/

    Calls: GET /webhooks/api/webhooks
    """
    permission_classes = [IsAdminUser]
    throttle_classes = [TransatelAdminThrottle]

    def get(self, request):
        endpoint = "/webhooks/api/webhooks"
        ok, data, api_status = _api_call("GET", endpoint)
        return Response({"success": ok, "data": data}, status=200 if ok else api_status)


class CreateWebhookView(APIView):
    """POST /api/v1/transatel/webhooks/

    Calls: POST /webhooks/api/webhooks
    Body: { "url": "https://...", "events": ["sim.status.changed"] }
    """
    permission_classes = [IsAdminUser]
    throttle_classes = [TransatelAdminThrottle]

    def post(self, request):
        endpoint = "/webhooks/api/webhooks"
        ok, data, api_status = _api_call("POST", endpoint, data=request.data)
        return Response({"success": ok, "data": data}, status=201 if ok else api_status)