"""Customer API for Change or upgrade plan (frontend request §2–§5, CTO v1.0 §05).

    GET  /api/v1/lines/<line_id>/change-plan/eligible/?term=24M
    POST /api/v1/lines/<line_id>/change-plan/quote/                      {plan_id, term}
    GET  /api/v1/lines/<line_id>/change-plan/quote/<quote_id>/documents/<type>/
    POST /api/v1/lines/<line_id>/change-plan/      Idempotency-Key; {quote_id, quote_token, consent_version, documents_opened}
    GET  /api/v1/change-plan/
    GET  /api/v1/change-plan/<reference>/
    POST /api/v1/change-plan/<reference>/cancel/

Logged-in customers only, and only their own lines and changes (404
otherwise). Errors are {code, message}. While PLAN_CHANGE_ENABLED is off the
journey answers 503 PLAN_CHANGE_UNAVAILABLE, except to staff with the dry-run
permission, whose changes are dry runs. Nothing here contacts the supplier.
"""

from django.shortcuts import get_object_or_404
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle, UserRateThrottle
from rest_framework.views import APIView

from apps.add_line.models import Line
from apps.sim_change.services import idempotency
from apps.sim_change.services.transitions import TransitionError

from .models import PlanChangeQuote, PlanChangeRequest
from .services import changes, eligibility, presenter, quote, transitions
from .services.gate import PlanChangeError, require_mode


def _no_store(response: Response) -> Response:
    response["Cache-Control"] = "no-store"
    return response


def _error(exc) -> Response:
    message = getattr(exc, "message", None) or str(exc)
    return _no_store(Response({"code": exc.code, "message": message}, status=exc.http_status))


def _client_ip(request):
    forwarded = request.META.get("HTTP_X_FORWARDED_FOR", "")
    return (forwarded.split(",")[0].strip() if forwarded else request.META.get("REMOTE_ADDR")) or None


class _CustomerView(APIView):
    permission_classes = [IsAuthenticated]

    def own_line(self, request, line_id) -> Line:
        return get_object_or_404(Line.objects.select_related("plan", "sim"), uuid=line_id, owner=request.user)

    def own_change(self, request, reference) -> PlanChangeRequest:
        return get_object_or_404(
            PlanChangeRequest.objects.select_related("quote", "line"), reference=reference, owner=request.user)


class EligibleView(_CustomerView):
    def get(self, request, line_id):
        line = self.own_line(request, line_id)
        try:
            mode = require_mode(request.user, line)
        except PlanChangeError as exc:
            return _error(exc)
        assessment = eligibility.assess(line, mode, request.query_params.get("term") or None)
        return _no_store(Response(presenter.eligible_view(assessment)))


class QuoteView(_CustomerView):
    throttle_classes = [UserRateThrottle, ScopedRateThrottle]
    throttle_scope = "plan_change_quote"

    def post(self, request, line_id):
        line = self.own_line(request, line_id)
        try:
            mode = require_mode(request.user, line)
            built = quote.build_quote(request.user, line, mode, request.data.get("plan_id"), request.data.get("term"))
        except PlanChangeError as exc:
            return _error(exc)
        return _no_store(Response(quote.view(built), status=status.HTTP_201_CREATED))


class DocumentView(_CustomerView):
    def get(self, request, line_id, quote_id, doc_type):
        line = self.own_line(request, line_id)
        found = get_object_or_404(PlanChangeQuote, reference=quote_id, line=line, owner=request.user)
        try:
            require_mode(request.user, line)
            return changes.open_document(found, doc_type)
        except PlanChangeError as exc:
            return _error(exc)


class CreateView(_CustomerView):
    throttle_classes = [UserRateThrottle, ScopedRateThrottle]
    throttle_scope = "plan_change_create"

    def post(self, request, line_id):
        line = self.own_line(request, line_id)
        try:
            mode = require_mode(request.user, line)
            started = idempotency.begin(
                request.user, f"plan_change:{line.uuid}", request.headers.get("Idempotency-Key", ""), request.data)
        except (PlanChangeError, TransitionError) as exc:
            return _error(exc)
        if isinstance(started, dict):  # replay of a request that already succeeded
            return _no_store(Response(started["body"], status=started["status_code"]))
        try:
            change = changes.submit(request.user, line, mode, request.data, ip=_client_ip(request),
                                    user_agent=request.META.get("HTTP_USER_AGENT", ""))
        except PlanChangeError as exc:
            idempotency.forget(started)
            return _error(exc)
        except Exception:
            idempotency.forget(started)
            raise
        body = presenter.request_view(change)
        idempotency.finish(started, status.HTTP_201_CREATED, body)
        return _no_store(Response(body, status=status.HTTP_201_CREATED))


class ListView(_CustomerView):
    def get(self, request):
        changes_qs = (PlanChangeRequest.objects.filter(owner=request.user)
                      .select_related("quote", "line").order_by("-created_at")[:20])
        return _no_store(Response({"changes": [presenter.request_view(c) for c in changes_qs]}))


class DetailView(_CustomerView):
    def get(self, request, reference):
        return _no_store(Response(presenter.request_view(self.own_change(request, reference))))


class CancelView(_CustomerView):
    def post(self, request, reference):
        change = self.own_change(request, reference)
        try:
            change = transitions.cancel(change, actor=request.user, by_customer=True)
        except PlanChangeError as exc:
            return _error(exc)
        return _no_store(Response(presenter.request_view(change)))
