"""Guest access to ONE order for returns (Returns CTO Addendum v1.1 Q6; v1.0 D3).

1. `request_link(order_ref, email)` — the customer gives the order reference
   and the email they used. Only if both match a paid order is a link sent,
   and only ever to the ORDER's own email (the address typed in is never
   used to send). The caller always shows the same reply, so nothing about
   the order is revealed. At most RETURNS_GUEST_LINK_MAX_PER_HOUR links per
   order per hour (plus per-IP throttling in the view).
2. `redeem(token, request)` — single use, RETURNS_GUEST_LINK_TTL_MINUTES. It
   proves present control of the order's inbox, not identity or historic
   ownership. It creates a guest session for that order only.
3. The session secret lives only in an HttpOnly, Secure, SameSite=Strict,
   host-only cookie (hash in the database), bound to the browser
   (user-agent hash), with an absolute expiry and an idle expiry.

A guest session can view that order's returnable items and its own return
cases, open a return, withdraw one, or ask for a review. It can never change
a refund destination, link an account, or see other orders. Reference +
postcode alone never gives access.
"""

from __future__ import annotations

import hashlib
import logging
import secrets
from datetime import timedelta
from urllib.parse import urlencode

from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.db import transaction
from django.utils import timezone
from django.utils.html import escape

from apps.orders.models import CheckoutPayment

from ..models import ReturnAccessLink, ReturnGuestSession

logger = logging.getLogger("apps.returns")

LINK_SENT_MESSAGE = ("If those details match an order, we've emailed a secure link to the email address "
                     "used for the order. It works once and expires in {minutes} minutes.")


class AccessRefused(Exception):
    def __init__(self, code: str, message: str, status: int = 400):
        super().__init__(message)
        self.code, self.message, self.status = code, message, status


INVALID_LINK = AccessRefused("INVALID_LINK", "This link isn't valid. Please request a new one.", 404)
LINK_EXPIRED = AccessRefused("LINK_EXPIRED", "This link has expired. Please request a new one.", 410)
LINK_USED = AccessRefused("LINK_USED", "This link has already been used. Please request a new one.", 410)


def enabled() -> bool:
    return bool(getattr(settings, "RETURNS_SELF_SERVICE_ENABLED", False))


def _hash(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def _setting(name: str, default: int) -> int:
    return int(getattr(settings, name, default))


def link_minutes() -> int:
    return _setting("RETURNS_GUEST_LINK_TTL_MINUTES", 30)


def session_minutes() -> int:
    return _setting("RETURNS_GUEST_SESSION_MINUTES", 60)


def idle_minutes() -> int:
    return _setting("RETURNS_GUEST_SESSION_IDLE_MINUTES", 15)


def mask_email(email: str) -> str:
    local, _, domain = (email or "").partition("@")
    if not domain:
        return ""
    return f"{local[:1]}{'*' * max(len(local) - 1, 1)}@{domain}"


def user_agent_hash(request) -> str:
    return hashlib.sha256((request.META.get("HTTP_USER_AGENT") or "").encode()).hexdigest()


def link_url(raw: str) -> str:
    base = (getattr(settings, "FRONTEND_URL", "") or "").rstrip("/")
    path = "/" + str(getattr(settings, "RETURNS_LINK_PATH", "returns-refunds-repairs")).strip("/")
    return f"{base}{path}?{urlencode({'return_link': raw})}"


def _send(payment: CheckoutPayment, raw: str) -> bool:
    url = link_url(raw)
    minutes = link_minutes()
    text = (f"You asked to manage a return for order {payment.order_ref}.\n\n"
            f"Open this secure link within {minutes} minutes (it works once):\n{url}\n\n"
            "If you didn't ask for this, you can ignore this email — nothing has changed.")
    html = (f"<p>You asked to manage a return for order <strong>{escape(payment.order_ref)}</strong>.</p>"
            f"<p><a href=\"{escape(url)}\">Open your returns page</a> within {minutes} minutes "
            "(the link works once).</p><p>If you didn't ask for this, you can ignore this email — "
            "nothing has changed.</p>")
    try:
        msg = EmailMultiAlternatives(f"Your Zoiko Mobile returns link ({payment.order_ref})", text,
                                     getattr(settings, "DEFAULT_FROM_EMAIL", None), [payment.email])
        msg.attach_alternative(html, "text/html")
        msg.send()
        return True
    except Exception:
        logger.exception("Returns link email failed for %s", payment.order_ref)
        return False


# ── links ────────────────────────────────────────────────────────────────


def request_link(order_ref: str, email: str, *, ip: str | None = None) -> None:
    """Send a link if the details match; silently do nothing otherwise."""
    ref = (order_ref or "").strip().upper()[:24]
    email = (email or "").strip().lower()
    if not ref or not email:
        return
    payment = CheckoutPayment.objects.filter(order_ref=ref, status=CheckoutPayment.STATUS_PAID).first()
    if payment is None or not payment.email or payment.email.strip().lower() != email:
        return
    since = timezone.now() - timedelta(hours=1)
    with transaction.atomic():
        CheckoutPayment.objects.select_for_update().get(pk=payment.pk)  # serialise the per-order limit
        if ReturnAccessLink.objects.filter(payment=payment, created_at__gte=since).count() \
                >= _setting("RETURNS_GUEST_LINK_MAX_PER_HOUR", 3):
            logger.info("Returns link limit reached for %s", payment.order_ref)
            return
        raw = secrets.token_urlsafe(32)
        link = ReturnAccessLink.objects.create(
            payment=payment, token_hash=_hash(raw), sent_to=mask_email(payment.email), request_ip=ip,
            expires_at=timezone.now() + timedelta(minutes=link_minutes()),
        )
    if _send(payment, raw):
        ReturnAccessLink.objects.filter(pk=link.pk).update(delivered=True)


def redeem(raw_token: str, request) -> tuple[ReturnGuestSession, str]:
    """Use up a link and start a guest session. Returns (session, raw cookie secret)."""
    raw = (raw_token or "").strip()
    if not raw or len(raw) > 200:
        raise INVALID_LINK
    now = timezone.now()
    with transaction.atomic():
        link = ReturnAccessLink.objects.select_for_update().filter(token_hash=_hash(raw)).first()
        if link is None or link.revoked_at:
            raise INVALID_LINK
        if link.used_at:
            raise LINK_USED
        if link.expires_at <= now:
            raise LINK_EXPIRED
        link.used_at = now
        link.save(update_fields=["used_at"])
        ReturnAccessLink.objects.filter(payment_id=link.payment_id, used_at__isnull=True,
                                        revoked_at__isnull=True).update(revoked_at=now)
        secret = secrets.token_urlsafe(32)
        session = ReturnGuestSession.objects.create(
            payment_id=link.payment_id, link=link, secret_hash=_hash(secret),
            user_agent_hash=user_agent_hash(request), expires_at=now + timedelta(minutes=session_minutes()),
            last_used_at=now,
        )
    return session, secret


# ── session cookie ───────────────────────────────────────────────────────


def cookie_name() -> str:
    # "__Host-": Secure, Path=/ and no Domain (host-only). Plain HTTP in local
    # development can't carry a Secure cookie, so the prefix is dropped there.
    return "zm_returns" if settings.DEBUG else "__Host-zm_returns"


def set_cookie(response, secret: str) -> None:
    response.set_cookie(cookie_name(), secret, max_age=session_minutes() * 60, httponly=True,
                        secure=not settings.DEBUG, samesite="Strict", path="/")


def clear_cookie(response) -> None:
    response.delete_cookie(cookie_name(), path="/", samesite="Strict")


def resolve(request) -> ReturnGuestSession | None:
    """The live guest session this browser holds (and touch it), or None."""
    secret = request.COOKIES.get(cookie_name(), "") or ""
    if not secret or len(secret) > 100:
        return None
    now = timezone.now()
    session = (ReturnGuestSession.objects.select_related("payment")
               .filter(secret_hash=_hash(secret), revoked_at__isnull=True, expires_at__gt=now).first())
    if session is None:
        return None
    if session.user_agent_hash and session.user_agent_hash != user_agent_hash(request):
        return None
    if session.last_used_at + timedelta(minutes=idle_minutes()) <= now:
        return None
    ReturnGuestSession.objects.filter(pk=session.pk).update(last_used_at=now)
    return session


def end(session: ReturnGuestSession) -> None:
    ReturnGuestSession.objects.filter(pk=session.pk, revoked_at__isnull=True).update(revoked_at=timezone.now())


def throttle_key(request) -> str:
    secret = request.COOKIES.get(cookie_name(), "") or ""
    return _hash(secret)[:32] if secret else ""


# ── retention (Addendum Q14) ─────────────────────────────────────────────


def purge(older_than_hours: int | None = None) -> tuple[int, int]:
    """Delete links and sessions that ended more than N hours ago. Returns (links, sessions)."""
    hours = older_than_hours if older_than_hours is not None else _setting("RETURNS_ACCESS_RETENTION_HOURS", 24)
    cutoff = timezone.now() - timedelta(hours=hours)
    sessions, _ = ReturnGuestSession.objects.filter(expires_at__lt=cutoff).delete()
    links, _ = ReturnAccessLink.objects.filter(expires_at__lt=cutoff).delete()
    return links, sessions
