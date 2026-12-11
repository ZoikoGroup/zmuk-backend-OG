"""Feature switch, canary scope and request checks for /api/v1/activation/."""

import hashlib
from ipaddress import ip_address
from urllib.parse import urlsplit

from django.conf import settings


def _csv(value) -> set[str]:
    return {part.strip() for part in str(value or "").split(",") if part.strip()}


def feature_enabled() -> bool:
    return bool(getattr(settings, "ACTIVATION_STATUS_ENABLED", False))


def feature_open(*, user=None, order_ref: str = "") -> bool:
    """Is the journey open for this account or order (main switch + canary)?

    With no canary list set, the main switch alone decides. With a list set
    (Stage 3), only the listed account ids or order references get in.
    """
    if not feature_enabled():
        return False
    users = _csv(getattr(settings, "ACTIVATION_CANARY_USER_IDS", ""))
    orders = {ref.upper() for ref in _csv(getattr(settings, "ACTIVATION_CANARY_ORDER_REFS", ""))}
    if not users and not orders:
        return True
    if user is not None and getattr(user, "is_authenticated", False) and str(user.pk) in users:
        return True
    return bool(order_ref) and order_ref.upper() in orders


def _origin_of(value: str) -> str:
    parts = urlsplit(value or "")
    return f"{parts.scheme}://{parts.netloc}" if parts.scheme and parts.netloc else ""


def origin_allowed(request) -> bool:
    """CSRF defence for requests that rely on the guest pass cookie.

    Browsers send `Origin` (or at least `Referer`) on cross-site POSTs; if one
    is present it must be one of CSRF_TRUSTED_ORIGINS. Clients that send
    neither (curl, server-side) can't be holding a victim's cookie. Works
    together with the cookie's SameSite=Strict.
    """
    trusted = {o.strip().rstrip("/") for o in getattr(settings, "CSRF_TRUSTED_ORIGINS", []) if o.strip()}
    origin = (request.META.get("HTTP_ORIGIN") or "").strip()
    if origin == "null":            # sandboxed / opaque origin: never ours
        return False
    if not origin:
        origin = _origin_of(request.META.get("HTTP_REFERER", ""))
    if not origin:
        return True
    return origin.rstrip("/") in trusted


def client_ip(request) -> str | None:
    raw = (request.META.get("REMOTE_ADDR") or "").strip()
    try:
        return str(ip_address(raw))
    except ValueError:
        return None


def user_agent_hash(request) -> str:
    return hashlib.sha256((request.META.get("HTTP_USER_AGENT") or "").encode()).hexdigest()
