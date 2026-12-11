"""The guest order pass (CTO ZMUK-ACT-001 D4, section 04).

* 15 minutes (ACTIVATION_GRANT_MINUTES), read-only, ONE order.
* The raw secret (256 bits) goes only into an HttpOnly, Secure,
  SameSite=Strict, host-only cookie; the database keeps its SHA-256 hash.
* Bound to the browser that verified (user-agent hash): a cookie copied to
  another browser is refused.
* Never in a URL, a response body, localStorage, logs or analytics.
"""

import hashlib
import secrets
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from ..models import OrderAccessGrant
from .security import client_ip, user_agent_hash


def cookie_name() -> str:
    # "__Host-" makes the browser insist on Secure, Path=/ and no Domain, i.e.
    # a host-only cookie on the API. Plain HTTP in local development can't
    # carry a Secure cookie, so the prefix is dropped there.
    return "zm_activation" if settings.DEBUG else "__Host-zm_activation"


def _hash(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def minutes() -> int:
    return int(getattr(settings, "ACTIVATION_GRANT_MINUTES", 15))


def issue(order_ref: str, request) -> tuple[OrderAccessGrant, str]:
    secret = secrets.token_urlsafe(32)
    grant = OrderAccessGrant.objects.create(
        secret_hash=_hash(secret),
        order_ref=order_ref,
        expires_at=timezone.now() + timedelta(minutes=minutes()),
        user_agent_hash=user_agent_hash(request),
        ip_address=client_ip(request),
    )
    return grant, secret


def set_cookie(response, secret: str) -> None:
    response.set_cookie(
        cookie_name(), secret,
        max_age=minutes() * 60,
        httponly=True,
        secure=not settings.DEBUG,
        samesite="Strict",
        path="/",
    )


def clear_cookie(response) -> None:
    response.delete_cookie(cookie_name(), path="/", samesite="Strict")


def raw_secret(request) -> str:
    return request.COOKIES.get(cookie_name(), "") or ""


def resolve(request) -> OrderAccessGrant | None:
    """The live pass this browser holds, or None."""
    secret = raw_secret(request)
    if not secret or len(secret) > 100:
        return None
    grant = OrderAccessGrant.objects.filter(
        secret_hash=_hash(secret), revoked_at__isnull=True, expires_at__gt=timezone.now(),
    ).first()
    if grant is None:
        return None
    if grant.user_agent_hash and grant.user_agent_hash != user_agent_hash(request):
        return None
    OrderAccessGrant.objects.filter(pk=grant.pk).update(last_used_at=timezone.now())
    return grant


def session_key(request) -> str:
    """A throttle key for the browser session holding a pass (never the secret)."""
    secret = raw_secret(request)
    return _hash(secret)[:32] if secret else ""


def revoke(grant: OrderAccessGrant) -> None:
    with transaction.atomic():
        OrderAccessGrant.objects.filter(pk=grant.pk, revoked_at__isnull=True).update(revoked_at=timezone.now())
