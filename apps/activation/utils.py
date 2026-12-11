import logging
import secrets
from datetime import timedelta

from django.conf import settings
from django.contrib.auth.hashers import make_password, check_password
from django.core.mail import send_mail
from django.db import transaction
from django.utils import timezone

from .models import EmailOtp

logger = logging.getLogger("apps.activation")

# --- tunables ---
OTP_TTL_MINUTES = 10
OTP_MAX_ATTEMPTS = 5
OTP_RESEND_COOLDOWN_SECONDS = 60
# Codes one email address may be sent per rolling hour. With 5 tries per
# code this caps guessing at 25 tries an hour per email, and stops the
# endpoint being used to flood someone's inbox.
OTP_MAX_PER_EMAIL_PER_HOUR = 5
OTP_PURPOSE_ACTIVATION = "sim_activation"
# Guest order verification on /api/v1/activation/ (CTO ZMUK-ACT-001): the
# code is tied to one order and used up by the check itself.
OTP_PURPOSE_GUEST = "activation_guest"

# Every failed check returns the same code and message, whether the code was
# wrong, expired, locked or never requested (CTO ZMUK-ACT-001 P0 "uniform
# failures", A04): a reply must not reveal whether a live code exists for an
# email. The real reason is only logged, without the email or code.
OTP_INVALID = "OTP_INVALID"
OTP_INVALID_MESSAGE = "That code isn't valid. Check it and try again, or request a new code."


class OtpSendError(Exception):
    """The code could not be emailed. Nothing usable was left behind."""


def normalise_email(email: str) -> str:
    return (email or "").strip().lower()


def generate_otp_code() -> str:
    """Cryptographically secure 6-digit code (000000-999999).

    Uses `secrets`, not `random` — `random` is predictable and unsafe for OTPs.
    """
    return f"{secrets.randbelow(10 ** 6):06d}"


def _from_email() -> str:
    return getattr(settings, "DEFAULT_FROM_EMAIL", None) or settings.EMAIL_HOST_USER


def _print_to_console(email: str, code: str, reason: str = "") -> None:
    """Local development only: show the code in the runserver terminal when the
    mailbox rejects the send. Never called unless settings.DEBUG is True, so a
    live code can't end up in production logs.
    """
    line = "=" * 60
    print(line)
    print("[OTP] Real email could NOT be sent — printing code instead (DEBUG only).")
    if reason:
        print(f"[OTP] Send error: {reason}")
    print(f"[OTP] To:   {email}")
    print(f"[OTP] Code: {code}   (valid {OTP_TTL_MINUTES} min)")
    print(line)


def can_resend(email: str, purpose: str = OTP_PURPOSE_ACTIVATION) -> bool:
    """Rate-limit: a short cooldown between codes, and an hourly cap per email."""
    now = timezone.now()
    recent = EmailOtp.objects.filter(email=email, purpose=purpose)
    last = recent.order_by("-created_at").first()
    if last is not None and (now - last.created_at).total_seconds() < OTP_RESEND_COOLDOWN_SECONDS:
        return False
    sent_last_hour = recent.filter(created_at__gte=now - timedelta(hours=1)).count()
    return sent_last_hour < OTP_MAX_PER_EMAIL_PER_HOUR


def create_and_send_otp(email: str, purpose: str = OTP_PURPOSE_ACTIVATION, order_ref: str = "") -> EmailOtp:
    """Generate a code, store its hash, and email it.

    If the email can't be sent:
      * in local development (DEBUG) the code is printed to the terminal so the
        flow can still be tested;
      * otherwise the code is deleted and `OtpSendError` is raised, so the
        customer is told it wasn't sent (and isn't blocked by the cooldown) and
        no live code is ever written to the logs.
    """
    code = generate_otp_code()

    otp = EmailOtp.objects.create(
        email=email,
        purpose=purpose,
        order_ref=order_ref,
        code_hash=make_password(code),
        expires_at=timezone.now() + timedelta(minutes=OTP_TTL_MINUTES),
    )

    try:
        send_mail(
            subject="Your Zoiko Mobile verification code",
            message=(
                f"Your verification code is: {code}\n\n"
                f"This code expires in {OTP_TTL_MINUTES} minutes.\n"
                f"If you didn't request this, you can safely ignore this email."
            ),
            from_email=_from_email(),
            recipient_list=[email],
            fail_silently=False,
        )
    except Exception as exc:
        if settings.DEBUG:
            _print_to_console(email, code, reason=f"{type(exc).__name__}: {exc}")
            return otp
        # No recipient, code or raw server error in the logs.
        logger.error("Activation OTP email could not be sent: %s", type(exc).__name__)
        otp.delete()
        raise OtpSendError(type(exc).__name__) from exc

    logger.info("Activation OTP email sent.")
    return otp


def _latest_unused_otp(email: str, purpose: str):
    return (
        EmailOtp.objects
        .filter(email=email, purpose=purpose, is_used=False)
        .order_by("-created_at")
        .first()
    )


_dummy_hash = None


def _burn_hash_check(code: str) -> None:
    """Run one hash check against a throwaway hash, so a request for an email
    with no live code takes as long as one with a code (no timing hint)."""
    global _dummy_hash
    if _dummy_hash is None:
        _dummy_hash = make_password(generate_otp_code())
    check_password(code, _dummy_hash)


def _fail(reason: str):
    logger.info("Activation OTP check failed: %s", reason)
    return False, OTP_INVALID, OTP_INVALID_MESSAGE


def verify_otp(email: str, code: str, purpose: str = OTP_PURPOSE_ACTIVATION):
    """Check a code. On success marks `verified` (does NOT consume it).

    Returns (ok: bool, error_code: str, message: str); error_code is "" on
    success. Every failure gives the same code and message (see OTP_INVALID).
    The lock after OTP_MAX_ATTEMPTS still applies: a locked code never passes.
    """
    otp = _latest_unused_otp(email, purpose)
    if otp is None or otp.expires_at <= timezone.now():
        _burn_hash_check(code)
        return _fail("no live code")

    if otp.attempts >= OTP_MAX_ATTEMPTS:
        _burn_hash_check(code)
        return _fail("locked")

    if not check_password(code, otp.code_hash):
        otp.attempts += 1
        otp.save(update_fields=["attempts"])
        return _fail("wrong code")

    otp.verified = True
    otp.save(update_fields=["verified"])
    return True, "", "Email verified."


def consume_verified_otp(email: str, purpose: str = OTP_PURPOSE_ACTIVATION) -> bool:
    """Require a verified, unexpired, unused code and consume it.

    Called from the activation save so the OTP is enforced server-side even if
    the frontend is bypassed.
    """
    otp = (
        EmailOtp.objects
        .filter(
            email=email,
            purpose=purpose,
            verified=True,
            is_used=False,
            expires_at__gt=timezone.now(),
        )
        .order_by("-created_at")
        .first()
    )
    if otp is None:
        return False

    # Conditional update: two submits racing for the same code can't both win.
    return EmailOtp.objects.filter(pk=otp.pk, is_used=False).update(is_used=True) == 1


def verify_and_consume_order_otp(email: str, order_ref: str, code: str) -> bool:
    """Guest order check (CTO ZMUK-ACT-001 P0): a correct code is used up by
    this same call, inside one locked transaction, so it can never be replayed
    or used by a second request. Tied to one order. Same failure for every
    reason (see OTP_INVALID); the lock after OTP_MAX_ATTEMPTS still applies.
    """
    with transaction.atomic():
        otp = (
            EmailOtp.objects.select_for_update()
            .filter(email=email, purpose=OTP_PURPOSE_GUEST, order_ref=order_ref, is_used=False)
            .order_by("-created_at")
            .first()
        )
        if otp is None or otp.expires_at <= timezone.now():
            _burn_hash_check(code)
            _fail("no live code")
            return False
        if otp.attempts >= OTP_MAX_ATTEMPTS:
            _burn_hash_check(code)
            _fail("locked")
            return False
        if not check_password(code, otp.code_hash):
            otp.attempts += 1
            otp.save(update_fields=["attempts"])
            _fail("wrong code")
            return False
        otp.verified = True
        otp.is_used = True
        otp.save(update_fields=["verified", "is_used"])
    return True
