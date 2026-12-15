"""Activate your SIM endpoints (public, no login).

Errors use the shared shape  { "code", "message", "errors"? }  so the frontend
can show `message` as given and branch on `code`. `detail` repeats `message`
for the current frontend, which still reads it; it will be removed once the
frontend has moved to `message`.

Codes: VALIDATION_ERROR, RATE_LIMITED, EMAIL_SEND_FAILED, OTP_INVALID,
VERIFICATION_REQUIRED. OTP_INVALID covers every failed code check (wrong,
expired, locked or never requested) with one message, so a reply never
reveals whether a live code exists (CTO ZMUK-ACT-001 A04).
"""

import math

from django.conf import settings
from rest_framework import status
from rest_framework.exceptions import Throttled, ValidationError
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.throttling import SimpleRateThrottle
from rest_framework.views import APIView

from .serializers import (
    SimActivationSerializer,
    OtpRequestSerializer,
    OtpVerifySerializer,
)
from .utils import (
    OtpSendError,
    create_and_send_otp,
    verify_otp,
    consume_verified_otp,
    can_resend,
    OTP_TTL_MINUTES,
)


def _error(code, message, http_status, errors=None, headers=None):
    body = {"code": code, "message": message, "detail": message}
    if errors:
        body["errors"] = errors
    return Response(body, status=http_status, headers=headers)


def _flatten(errors):
    """{"field": ["text", ...]} -> {"field": "text"} (first message per field)."""
    flat = {}
    for field, messages in (errors or {}).items():
        if isinstance(messages, (list, tuple)) and messages:
            flat[field] = str(messages[0])
        elif isinstance(messages, dict):
            flat[field] = _flatten(messages)
        else:
            flat[field] = str(messages)
    return flat


def _legacy_closed():
    """The July 2026 form endpoints, once ACTIVATION_LEGACY_FORM_ENABLED is off
    (the frontend uses /api/v1/activation/ instead). Old rows stay frozen."""
    if getattr(settings, "ACTIVATION_LEGACY_FORM_ENABLED", True):
        return None
    return _error("GONE", "This page has moved. Please refresh and use the new SIM set-up page.",
                  status.HTTP_410_GONE)


# ── Rate limits per IP address (per-email limits live in utils.can_resend) ──


class _IPThrottle(SimpleRateThrottle):
    def get_cache_key(self, request, view):
        return self.cache_format % {"scope": self.scope, "ident": self.get_ident(request)}


class OtpRequestThrottle(_IPThrottle):
    # Each accepted call sends an email.
    scope = "activation_otp_request"
    rate = "10/hour"


class OtpVerifyThrottle(_IPThrottle):
    scope = "activation_otp_verify"
    rate = "30/hour"


class ActivationSubmitThrottle(_IPThrottle):
    scope = "activation_submit"
    rate = "20/hour"


class _ActivationView(APIView):
    permission_classes = [AllowAny]

    def handle_exception(self, exc):
        if isinstance(exc, Throttled):
            wait = math.ceil(exc.wait) if exc.wait else None
            return _error(
                "RATE_LIMITED",
                "Too many attempts. Please wait a while and try again.",
                status.HTTP_429_TOO_MANY_REQUESTS,
                headers={"Retry-After": str(wait)} if wait else None,
            )
        if isinstance(exc, ValidationError):
            return _error(
                "VALIDATION_ERROR",
                "Please check the details you entered.",
                status.HTTP_400_BAD_REQUEST,
                errors=_flatten(exc.detail) if isinstance(exc.detail, dict) else None,
            )
        return super().handle_exception(exc)


class OtpRequestView(_ActivationView):
    """POST /api/otp/request/  { email }  -> emails a 6-digit code."""

    throttle_classes = [OtpRequestThrottle]

    def post(self, request):
        closed = _legacy_closed()
        if closed:
            return closed
        serializer = OtpRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        email = serializer.validated_data["email"]

        if not can_resend(email):
            return _error(
                "RATE_LIMITED",
                "Please wait a minute before requesting another code.",
                status.HTTP_429_TOO_MANY_REQUESTS,
            )

        try:
            create_and_send_otp(email)
        except OtpSendError:
            return _error(
                "EMAIL_SEND_FAILED",
                "We couldn't send your code just now. Please try again in a few minutes.",
                status.HTTP_502_BAD_GATEWAY,
            )

        return Response(
            {
                "message": "A 6-digit code has been sent to your email.",
                "expires_in": OTP_TTL_MINUTES * 60,
            },
            status=status.HTTP_200_OK,
        )


class OtpVerifyView(_ActivationView):
    """POST /api/otp/verify/  { email, otp }  -> { verified: true } on success."""

    throttle_classes = [OtpVerifyThrottle]

    def post(self, request):
        closed = _legacy_closed()
        if closed:
            return closed
        serializer = OtpVerifySerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        email = serializer.validated_data["email"]
        code = serializer.validated_data["otp"]

        ok, error_code, message = verify_otp(email, code)
        if not ok:
            return _error(error_code, message, status.HTTP_400_BAD_REQUEST)

        return Response(
            {"verified": True, "message": message},
            status=status.HTTP_200_OK,
        )


class SimActivationView(_ActivationView):
    """POST /api/activate/  -> saves only if a verified OTP exists for the email."""

    throttle_classes = [ActivationSubmitThrottle]

    def post(self, request):
        closed = _legacy_closed()
        if closed:
            return closed
        serializer = SimActivationSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        email = serializer.validated_data["email"]

        # ENFORCED server-side: a verified, unused, unexpired OTP must exist.
        if not consume_verified_otp(email):
            return _error(
                "VERIFICATION_REQUIRED",
                "Please verify your email with the code before submitting.",
                status.HTTP_400_BAD_REQUEST,
            )

        serializer.save()

        return Response(
            {"message": "SIM activation request submitted successfully."},
            status=status.HTTP_201_CREATED,
        )
