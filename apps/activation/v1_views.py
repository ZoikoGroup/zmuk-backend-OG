"""Activate your SIM: status and set-up API (CTO ZMUK-ACT-001 v1.0, section 04).

    POST /api/v1/activation/guest/start/    {order_ref, email}       same reply always
    POST /api/v1/activation/guest/verify/   {order_ref, email, otp}  sets the pass cookie
    POST /api/v1/activation/guest/end/                               revokes the pass
    POST /api/v1/activation/sim-match/      {iccid, order_ref?}      matched yes/no
    GET  /api/v1/activation/status/         [?order_ref=]            whitelisted status
    POST /api/v1/activation/assistance/     {kind, order_ref?}       one case per problem

Who may call: a signed-in customer (token header) for their OWN orders, or a
guest holding a valid pass cookie for ONE order. Nothing here activates,
swaps or changes anything at Transatel, shows eSIM credentials, or links a
SIM to an account. All off unless ACTIVATION_STATUS_ENABLED.

Errors: {code, message, detail, errors?}. Codes: FEATURE_DISABLED,
NOT_VERIFIED, ORIGIN_NOT_ALLOWED, VALIDATION_ERROR, RATE_LIMITED, OTP_INVALID,
SIM_MATCH_LIMIT, HELP_NOT_NEEDED.
"""

from rest_framework import status
from rest_framework.response import Response

from apps.orders.models import CheckoutPayment

from .models import ActivationAssistanceCase as Case
from .serializers import AssistanceSerializer, GuestStartSerializer, GuestVerifySerializer, SimMatchSerializer
from .services import assistance, grants, guest, sim_match
from .services import status as status_service
from .services.security import feature_enabled, feature_open, origin_allowed
from .utils import OTP_INVALID, OTP_INVALID_MESSAGE, OTP_TTL_MINUTES
from .views import _ActivationView, _error, _IPThrottle


# ── Throttles ────────────────────────────────────────────────────────────────


class GuestStartThrottle(_IPThrottle):
    scope = "activation_guest_start"


class GuestVerifyThrottle(_IPThrottle):
    scope = "activation_guest_verify"


class SimMatchThrottle(_IPThrottle):
    scope = "activation_sim_match"


class AssistanceThrottle(_IPThrottle):
    scope = "activation_assistance"


class StatusThrottle(_IPThrottle):
    """Per account when signed in, otherwise per IP."""

    scope = "activation_status"

    def get_cache_key(self, request, view):
        user = getattr(request, "user", None)
        ident = f"user:{user.pk}" if user is not None and user.is_authenticated else self.get_ident(request)
        return self.cache_format % {"scope": self.scope, "ident": ident}


class GuestSessionThrottle(_IPThrottle):
    """Per guest pass, i.e. per browser session (sir's answer 3, 11 Dec)."""

    scope = "activation_status_session"

    def get_cache_key(self, request, view):
        key = grants.session_key(request)
        return self.cache_format % {"scope": self.scope, "ident": key} if key else None


def _no_store(response):
    response["Cache-Control"] = "no-store"
    return response


def _disabled():
    return _error("FEATURE_DISABLED", "This service isn't available yet. Please contact our support team.",
                  status.HTTP_404_NOT_FOUND)


class _V1View(_ActivationView):
    """Shared checks: main switch, and Origin on every POST (CSRF, A05)."""

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        self._refusal = None
        if not feature_enabled():
            self._refusal = _disabled()
        elif request.method == "POST" and not origin_allowed(request):
            self._refusal = _error("ORIGIN_NOT_ALLOWED", "This request wasn't accepted.", status.HTTP_403_FORBIDDEN)

    def dispatch(self, request, *args, **kwargs):
        response = super().dispatch(request, *args, **kwargs)
        return _no_store(response)

    def subject(self, request):
        """("account", user) | ("guest", grant) | (None, None)."""
        user = getattr(request, "user", None)
        if user is not None and user.is_authenticated:
            return "account", user
        grant = grants.resolve(request)
        if grant is not None:
            return "guest", grant
        return None, None

    def not_verified(self):
        return _error("NOT_VERIFIED", "Please verify your order or sign in first.", status.HTTP_401_UNAUTHORIZED)

    def guest_payment(self, grant):
        return CheckoutPayment.objects.filter(order_ref=grant.order_ref).first()


# ── Guest verification ───────────────────────────────────────────────────────


class GuestStartView(_V1View):
    throttle_classes = [GuestStartThrottle]

    def post(self, request):
        if self._refusal:
            return self._refusal
        s = GuestStartSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        guest.start(s.validated_data["order_ref"], s.validated_data["email"])
        return Response({"message": guest.START_MESSAGE, "expires_in": OTP_TTL_MINUTES * 60})


class GuestVerifyView(_V1View):
    throttle_classes = [GuestVerifyThrottle]

    def post(self, request):
        if self._refusal:
            return self._refusal
        s = GuestVerifySerializer(data=request.data)
        s.is_valid(raise_exception=True)
        issued = guest.verify(s.validated_data["order_ref"], s.validated_data["email"],
                              s.validated_data["otp"], request)
        if issued is None:
            return _error(OTP_INVALID, OTP_INVALID_MESSAGE, status.HTTP_400_BAD_REQUEST)
        grant, secret = issued
        response = Response({"verified": True, "expires_in": grants.minutes() * 60})
        grants.set_cookie(response, secret)
        return response


class GuestEndView(_V1View):
    throttle_classes = [GuestVerifyThrottle]

    def post(self, request):
        if self._refusal:
            return self._refusal
        grant = grants.resolve(request)
        if grant is not None:
            grants.revoke(grant)
        response = Response({"ended": True})
        grants.clear_cookie(response)
        return response


# ── Status ───────────────────────────────────────────────────────────────────


class StatusView(_V1View):
    throttle_classes = [StatusThrottle, GuestSessionThrottle]

    def get(self, request):
        if self._refusal:
            return self._refusal
        kind, who = self.subject(request)
        if kind is None:
            return self.not_verified()
        if kind == "account":
            if not feature_open(user=who):
                return _disabled()
            order_ref = guest.normalise_order_ref(request.query_params.get("order_ref", ""))
            return Response(status_service.account_status(who, order_ref))
        if not feature_open(order_ref=who.order_ref):
            return _disabled()
        payment = self.guest_payment(who)
        if payment is None:
            return self.not_verified()
        return Response({
            "orders": [status_service.order_status(payment)],
            "pass_expires_at": who.expires_at.isoformat(),
        })


# ── SIM match ────────────────────────────────────────────────────────────────


class SimMatchView(_V1View):
    throttle_classes = [SimMatchThrottle, GuestSessionThrottle]

    def post(self, request):
        if self._refusal:
            return self._refusal
        kind, who = self.subject(request)
        if kind is None:
            return self.not_verified()
        s = SimMatchSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        iccid = sim_match.normalise_iccid(s.validated_data["iccid"])
        if iccid is None:
            return _error("VALIDATION_ERROR", "Please check the details you entered.", status.HTTP_400_BAD_REQUEST,
                          errors={"iccid": "Enter the 18 to 22 digit SIM number printed on your SIM card."})
        if kind == "account":
            if not feature_open(user=who):
                return _disabled()
            sim = sim_match.match_for_account(who, guest.normalise_order_ref(s.validated_data.get("order_ref", "")),
                                              iccid)
        else:
            if not feature_open(order_ref=who.order_ref):
                return _disabled()
            try:
                sim = sim_match.match_for_grant(who, iccid)
            except sim_match.SimMatchLimit:
                return _error("SIM_MATCH_LIMIT",
                              "That SIM number doesn't match this order. Please ask our team for help.",
                              status.HTTP_429_TOO_MANY_REQUESTS)
        if sim is None:
            return Response({"matched": False})
        return Response({"matched": True, "sim_type": sim.sim_type_key})


# ── Assistance ───────────────────────────────────────────────────────────────


class AssistanceView(_V1View):
    throttle_classes = [AssistanceThrottle, GuestSessionThrottle]

    def post(self, request):
        if self._refusal:
            return self._refusal
        kind, who = self.subject(request)
        if kind is None:
            return self.not_verified()
        s = AssistanceSerializer(data=request.data)
        s.is_valid(raise_exception=True)

        if kind == "account":
            if not feature_open(user=who):
                return _disabled()
            order_ref = guest.normalise_order_ref(s.validated_data.get("order_ref", ""))
            order_status = None
            if order_ref:
                payment = CheckoutPayment.objects.filter(order_ref=order_ref, user=who).first()
                if payment is None:
                    return _error("VALIDATION_ERROR", "Please check the details you entered.",
                                  status.HTTP_400_BAD_REQUEST, errors={"order_ref": "Choose one of your orders."})
                order_status = status_service.order_status(payment, account_user=who)
            call = dict(channel=Case.Channel.ACCOUNT, order_status=order_status, order_ref=order_ref, user=who)
        else:
            if not feature_open(order_ref=who.order_ref):
                return _disabled()
            payment = self.guest_payment(who)
            if payment is None:
                return self.not_verified()
            call = dict(channel=Case.Channel.GUEST, order_status=status_service.order_status(payment),
                        order_ref=who.order_ref,
                        sim_match_failed=who.sim_match_attempts > 0 and who.sim_matched_at is None)
        try:
            case, created = assistance.request_help(kind=s.validated_data["kind"], **call)
        except assistance.HelpRefused as exc:
            return _error(exc.code, exc.message, exc.http_status)
        return Response(
            {"reference": case.reference, "status": case.status,
             "message": "Thanks. Our team will look into this and contact you."},
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )
