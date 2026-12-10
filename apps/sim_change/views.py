"""Customer API for Change SIM type (CTO v2.0 §8, Addendum v2.1).

    GET  /api/v1/lines/<line_id>/sim-type-options/
    POST /api/v1/lines/<line_id>/sim-type-changes/quote/      {target_type, device}
    POST /api/v1/lines/<line_id>/sim-type-changes/            Idempotency-Key; {target_type, device, quote, consent, delivery_address?}
    GET  /api/v1/sim-type-changes/
    GET  /api/v1/sim-type-changes/<case_id>/
    POST /api/v1/sim-type-changes/<case_id>/confirm/          {quote}
    POST /api/v1/sim-type-changes/<case_id>/cancel/           {expected_version?}
    POST /api/v1/sim-type-changes/<case_id>/confirm-receipt/  {confirm: true}   (no ICCID, CT-004 V1.2 §5)
    POST /api/v1/sim-type-changes/<case_id>/report-unauthorised/ {note?}
    POST /api/v1/sim-type-changes/<case_id>/activation-access/  → eSIM details once (flag-gated)
    POST /api/v1/sim-type-changes/<case_id>/installed/          customer says the eSIM is installed

Replace this SIM / lost or stolen (CT-004, CTO v1.1 Q6 and V1.2):

    GET  /api/v1/lines/<line_id>/security-incident/
    POST /api/v1/lines/<line_id>/security-incident/           {reason, confirm: true}
    GET  /api/v1/lines/<line_id>/sim-replacement-options/
    POST /api/v1/lines/<line_id>/sim-replacements/quote/      {reason, device}
    POST /api/v1/lines/<line_id>/sim-replacements/            Idempotency-Key; {reason, device, quote, consent, delivery_address?}
    GET  /api/v1/sim-replacements/  and  /api/v1/sim-replacements/<case_id>/
    POST /api/v1/sim-replacements/<case_id>/confirm/ | cancel/ | confirm-receipt/ |
         report-unauthorised/ | activation-access/ | installed/   (same bodies as above)

Every route needs a logged-in customer and only sees their own lines and
cases (404 otherwise, never revealing that another customer's exists).
Responses are `Cache-Control: no-store`. No customer request changes
anything at the supplier.
"""

from django.conf import settings
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import status
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import AnonRateThrottle, ScopedRateThrottle, UserRateThrottle
from rest_framework.views import APIView

from apps.add_line.models import Line

from .models import CaseKind, SimTypeChangeCase
from .services import eligibility, esim_access, idempotency, incidents, notifications, presenter, quote, replacement
# Our own case-request service, not the HTTP library: aliased so it is never
# mistaken for `requests` (it makes no outbound calls).
from .services import requests as case_requests
from .services.address import AddressError
from .services.transitions import TransitionError


def _error(exc: TransitionError) -> Response:
    body = {"code": exc.code, "message": str(exc)}
    if isinstance(exc, AddressError):
        body["errors"] = exc.errors
    if getattr(exc, "correlation_id", ""):
        body["correlation_id"] = exc.correlation_id
    return _no_store(Response(body, status=exc.http_status))


def _no_store(response: Response) -> Response:
    response["Cache-Control"] = "no-store"
    return response


def _client_ip(request):
    forwarded = request.META.get("HTTP_X_FORWARDED_FOR", "")
    return (forwarded.split(",")[0].strip() if forwarded else request.META.get("REMOTE_ADDR")) or None


class _CustomerView(APIView):
    permission_classes = [IsAuthenticated]
    # These are the CT-005 endpoints: they only ever see SIM type change
    # cases. CT-004 replacement cases have their own endpoints.
    case_kind = CaseKind.TYPE_CHANGE

    def own_line(self, request, line_id) -> Line:
        return get_object_or_404(Line.objects.select_related("sim", "plan"), uuid=line_id, owner=request.user)

    def own_case(self, request, case_id) -> SimTypeChangeCase:
        return get_object_or_404(
            SimTypeChangeCase.objects.select_related("line", "new_sim"), uuid=case_id, owner=request.user,
            case_kind=self.case_kind,
        )


class SimTypeOptionsView(_CustomerView):
    def get(self, request, line_id):
        result = eligibility.assess(request.user, self.own_line(request, line_id))
        code = status.HTTP_503_SERVICE_UNAVAILABLE if result.supplier_unavailable else status.HTTP_200_OK
        return _no_store(Response(presenter.options_view(result), status=code))


class SimTypeQuoteView(_CustomerView):
    def post(self, request, line_id):
        line = self.own_line(request, line_id)
        to_type = request.data.get("target_type")
        try:
            result = eligibility.assess(request.user, line, to_type=to_type)
            if to_type not in ("esim", "psim") or to_type == result.current_type:
                raise TransitionError("INVALID_TARGET", "Choose the other SIM type for this line.", 422)
            case_requests.raise_if_blocked(result)
            body = quote.build_quote(request.user, result, device=request.data.get("device") or {})
        except TransitionError as exc:
            return _error(exc)
        body["consent_wording_version"] = settings.SIM_CHANGE_CONSENT_VERSION
        return _no_store(Response(body))


class SimTypeChangeCreateView(_CustomerView):
    throttle_classes = [UserRateThrottle, ScopedRateThrottle]
    throttle_scope = "sim_change_create"

    def post(self, request, line_id):
        line = self.own_line(request, line_id)
        try:
            started = idempotency.begin(
                request.user, f"create:{line.uuid}", request.headers.get("Idempotency-Key", ""), request.data,
            )
        except TransitionError as exc:
            return _error(exc)
        if isinstance(started, dict):  # replay of a request that already succeeded
            return _no_store(Response(started["body"], status=started["status_code"]))

        try:
            case = case_requests.create_request(request.user, line, request.data, meta={
                "now": timezone.now().isoformat(), "ip": _client_ip(request),
                "user_agent": request.META.get("HTTP_USER_AGENT", ""),
            })
        except TransitionError as exc:
            idempotency.forget(started)
            return _error(exc)
        except Exception:
            idempotency.forget(started)
            raise
        body = presenter.case_view(case)
        idempotency.finish(started, status.HTTP_202_ACCEPTED, _jsonable(body))
        return _no_store(Response(body, status=status.HTTP_202_ACCEPTED))


class SimTypeChangeListView(_CustomerView):
    def get(self, request):
        cases = SimTypeChangeCase.objects.filter(
            owner=request.user, case_kind=self.case_kind,
        ).select_related("line", "new_sim")[:20]
        return _no_store(Response({"cases": [presenter.case_view(c) for c in cases]}))


class SimTypeChangeDetailView(_CustomerView):
    def get(self, request, case_id):
        case = self.own_case(request, case_id)
        response = _no_store(Response(presenter.case_view(case)))
        response["ETag"] = f'"{case.uuid}-v{case.version}"'
        return response


class _CaseActionView(_CustomerView):
    def act(self, request, case):  # pragma: no cover - overridden
        raise NotImplementedError

    def post(self, request, case_id):
        case = self.own_case(request, case_id)
        try:
            case = self.act(request, case)
        except TransitionError as exc:
            return _error(exc)
        return _no_store(Response(presenter.case_view(case), status=status.HTTP_202_ACCEPTED))


class SimTypeChangeConfirmView(_CaseActionView):
    def act(self, request, case):
        return case_requests.confirm_request(request.user, case, request.data.get("quote"))


class SimTypeChangeCancelView(_CaseActionView):
    def act(self, request, case):
        version = request.data.get("expected_version")
        return case_requests.cancel_request(request.user, case, int(version) if str(version or "").isdigit() else None)


class SimTypeChangeReceiptView(_CaseActionView):
    throttle_classes = [UserRateThrottle, ScopedRateThrottle]
    throttle_scope = "sim_change_receipt"

    def act(self, request, case):
        # Explicit customer action (CT-004 V1.2 §5 C). An "iccid" field, if an
        # older frontend still sends one, is ignored: it is not proof.
        if request.data.get("confirm") is not True:
            raise TransitionError("CONFIRMATION_REQUIRED", "Please confirm that your new SIM has arrived.", 422)
        return case_requests.confirm_receipt(request.user, case)


class SimTypeChangeReportView(_CaseActionView):
    throttle_classes = [UserRateThrottle, ScopedRateThrottle]
    throttle_scope = "sim_change_report"

    def act(self, request, case):
        return case_requests.report_unauthorised(request.user, case, str(request.data.get("note") or ""))


class SimTypeChangeEsimAccessView(_CustomerView):
    """POST /api/v1/sim-type-changes/<case_id>/activation-access/  → eSIM details, once.

    Fetched live from Transatel and never stored. The response must only be
    rendered inside the logged-in page; it is never cached or referred on.
    """

    throttle_classes = [UserRateThrottle, ScopedRateThrottle]
    throttle_scope = "sim_change_esim_access"

    def post(self, request, case_id):
        case = self.own_case(request, case_id)
        try:
            details = esim_access.open_access(request.user, case)
        except TransitionError as exc:
            return _error(exc)
        response = _no_store(Response(details))
        response["Pragma"] = "no-cache"
        response["Referrer-Policy"] = "no-referrer"
        response["X-Content-Type-Options"] = "nosniff"
        return response


class SimTypeChangeInstalledView(_CaseActionView):
    def act(self, request, case):
        return esim_access.report_installed(request.user, case)


class ReportFromLinkView(APIView):
    """POST /api/v1/sim-type-changes/report-unauthorised-link/  {token, note?}

    The "This wasn't me" link in customer alerts. Works without logging in
    (the customer's session may be the compromised one); the signed,
    time-limited token identifies the case. Returns nothing about the case.
    """

    permission_classes = [AllowAny]
    authentication_classes = []
    throttle_classes = [AnonRateThrottle, ScopedRateThrottle]
    throttle_scope = "sim_change_report_link"

    def post(self, request):
        try:
            notifications.report_from_link(str(request.data.get("token") or ""), str(request.data.get("note") or ""))
        except TransitionError as exc:
            return _error(exc)
        return _no_store(Response({"status": "received", "message": presenter.COPY["fraud"]},
                                  status=status.HTTP_202_ACCEPTED))


# ── CT-004: lost / stolen report and Replace this SIM ────────────────────


class SecurityIncidentView(_CustomerView):
    """GET  /api/v1/lines/<line_id>/security-incident/  → {"incident": … | null}
    POST /api/v1/lines/<line_id>/security-incident/  {reason, confirm: true}

    Self-service lost / stolen report (V1.2 §6): signed-in session, server-side
    ownership, an explicit confirmation and anti-abuse limits. No password
    re-entry and no SMS. The answer never says "barred" until the network has
    confirmed it. A second report returns the open incident (200).

    Urgent self-service is OFF until its release gates pass (Handoff §02,
    SIM_SECURITY_SELF_REPORT_ENABLED): POST then answers 403 ASSISTED_ONLY and
    every response carries `help` (the assisted-only wording, the "not
    recorded" wording and the support contact) so the frontend can show how
    to reach our team from another phone.
    """

    throttle_classes = [UserRateThrottle, ScopedRateThrottle]
    throttle_scope = "sim_security_report"

    def get_throttles(self):
        return super().get_throttles() if self.request.method == "POST" else []

    def get(self, request, line_id):
        line = self.own_line(request, line_id)
        incident = incidents.open_incident(line)  # a closed / withdrawn report is not shown
        return _no_store(Response({"incident": presenter.incident_view(incident) if incident else None,
                                   "help": presenter.incident_help()}))

    def post(self, request, line_id):
        line = self.own_line(request, line_id)
        if request.data.get("confirm") is not True:
            return _no_store(Response({"code": "CONFIRMATION_REQUIRED",
                                       "message": "Please confirm you want to report this SIM lost or stolen.",
                                       "help": presenter.incident_help()},
                                      status=422))
        try:
            incident, created = incidents.report(
                line, reported_by=request.user, reason=str(request.data.get("reason") or ""),
                channel="self_service", request=request,
            )
        except incidents.IncidentError as exc:
            response = _error(exc)
            response.data["help"] = presenter.incident_help()
            return response
        code = status.HTTP_201_CREATED if created else status.HTTP_200_OK
        return _no_store(Response({"incident": presenter.incident_view(incident), "help": presenter.incident_help()},
                                  status=code))


class SimReplacementOptionsView(_CustomerView):
    def get(self, request, line_id):
        line = self.own_line(request, line_id)
        results, shared_read = [], None
        for reason in replacement.reasons_for(line):
            result = replacement.assess(request.user, line, reason=reason, supplier_read=shared_read)
            shared_read = shared_read or result.read
            results.append(result)
        unavailable = any(r.supplier_unavailable for r in results)
        code = status.HTTP_503_SERVICE_UNAVAILABLE if unavailable else status.HTTP_200_OK
        return _no_store(Response(presenter.replacement_options_view(line, results), status=code))


class SimReplacementQuoteView(_CustomerView):
    def post(self, request, line_id):
        line = self.own_line(request, line_id)
        try:
            result = replacement.assess(request.user, line, reason=str(request.data.get("reason") or ""))
            replacement.raise_if_blocked(result)
            body = replacement.build_quote(request.user, result, device=request.data.get("device") or {})
        except TransitionError as exc:
            return _error(exc)
        body["consent_wording_version"] = settings.SIM_CHANGE_CONSENT_VERSION
        return _no_store(Response(body))


class SimReplacementCreateView(_CustomerView):
    throttle_classes = [UserRateThrottle, ScopedRateThrottle]
    throttle_scope = "sim_change_create"

    def post(self, request, line_id):
        line = self.own_line(request, line_id)
        try:
            started = idempotency.begin(
                request.user, f"replace:{line.uuid}", request.headers.get("Idempotency-Key", ""), request.data,
            )
        except TransitionError as exc:
            return _error(exc)
        if isinstance(started, dict):
            return _no_store(Response(started["body"], status=started["status_code"]))
        try:
            case = replacement.create_request(request.user, line, request.data, meta={
                "now": timezone.now().isoformat(), "ip": _client_ip(request),
                "user_agent": request.META.get("HTTP_USER_AGENT", ""),
            })
        except TransitionError as exc:
            idempotency.forget(started)
            return _error(exc)
        except Exception:
            idempotency.forget(started)
            raise
        body = presenter.case_view(case)
        idempotency.finish(started, status.HTTP_202_ACCEPTED, _jsonable(body))
        return _no_store(Response(body, status=status.HTTP_202_ACCEPTED))


# The case endpoints are the CT-005 ones, scoped to replacement cases only:
# a replacement is never reachable through /sim-type-changes/ and vice versa.


class SimReplacementListView(SimTypeChangeListView):
    case_kind = CaseKind.REPLACEMENT


class SimReplacementDetailView(SimTypeChangeDetailView):
    case_kind = CaseKind.REPLACEMENT


class SimReplacementConfirmView(SimTypeChangeConfirmView):
    case_kind = CaseKind.REPLACEMENT


class SimReplacementCancelView(SimTypeChangeCancelView):
    case_kind = CaseKind.REPLACEMENT


class SimReplacementReceiptView(SimTypeChangeReceiptView):
    case_kind = CaseKind.REPLACEMENT


class SimReplacementReportView(SimTypeChangeReportView):
    case_kind = CaseKind.REPLACEMENT


class SimReplacementEsimAccessView(SimTypeChangeEsimAccessView):
    case_kind = CaseKind.REPLACEMENT


class SimReplacementInstalledView(SimTypeChangeInstalledView):
    case_kind = CaseKind.REPLACEMENT


def _jsonable(value):
    """Datetimes → ISO strings so the stored replay matches a fresh response."""
    if isinstance(value, dict):
        return {k: _jsonable(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_jsonable(v) for v in value]
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return value
