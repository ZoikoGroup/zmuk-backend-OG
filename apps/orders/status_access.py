"""Order-bound polling credential for the checkout status lookups
(Returns CTO Addendum v1.1, Q5 — immediate P0).

`GET checkout/order-status/<order_ref>/` and `POST checkout/confirm/` used to
answer anyone who knew a CHK- reference. Now:

* create-intent returns a random `statusToken` with the client secret. Only a
  SHA-256 hash and an expiry are stored on the CheckoutPayment; the raw value
  is never stored or logged.
* The page sends it back in the `X-Checkout-Status-Token` header (or, for
  confirm, `status_token` in the body). Never in the URL.
* A wrong, expired or missing credential gets exactly the same answer as an
  unknown reference ({"found": false}, 404), so references can't be probed.

Rollout (Addendum Q5: "coordinate frontend rollout; verify outstanding
checkouts, then retire legacy access"): while
CHECKOUT_STATUS_LEGACY_ACCESS_ENABLED is on, a request with NO credential is
still answered exactly as before (including the Stripe PaymentIntent ID, which
the live page uses to call confirm), so the live page keeps working unchanged
until the frontend sends the credential. Credentialed requests never get the ID. A request that sends a
credential is always checked. Switch the setting off once the frontend is live
and checkouts started before it have finished.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
from datetime import timedelta

from django.conf import settings
from django.utils import timezone

from .models import CheckoutPayment

HEADER = "HTTP_X_CHECKOUT_STATUS_TOKEN"
BODY_FIELD = "status_token"


def _hash(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def ttl() -> timedelta:
    return timedelta(minutes=int(getattr(settings, "CHECKOUT_STATUS_TOKEN_TTL_MINUTES", 60)))


def legacy_access_enabled() -> bool:
    return bool(getattr(settings, "CHECKOUT_STATUS_LEGACY_ACCESS_ENABLED", True))


def issue(payment: CheckoutPayment) -> str:
    """Set a fresh credential on `payment` (not saved) and return the raw value once."""
    raw = secrets.token_urlsafe(32)
    payment.status_token_hash = _hash(raw)
    payment.status_token_expires_at = timezone.now() + ttl()
    return raw


def presented(request) -> str:
    """The credential the caller sent, or "" (header first, then body)."""
    raw = request.META.get(HEADER, "") or ""
    if not raw and request.method == "POST":
        try:
            raw = str((request.data or {}).get(BODY_FIELD) or "")
        except Exception:
            raw = ""
    return raw.strip()[:200]


def valid(payment: CheckoutPayment, raw: str) -> bool:
    if not raw or not payment.status_token_hash or payment.status_token_expires_at is None:
        return False
    if payment.status_token_expires_at <= timezone.now():
        return False
    return hmac.compare_digest(payment.status_token_hash, _hash(raw))


def resolve(request, order_ref: str) -> tuple[CheckoutPayment | None, bool]:
    """(payment, scoped) for this request, or (None, False) when it must be refused.

    `scoped` is True when a valid credential was presented; False means the
    payment was returned only under legacy (reference-only) access.
    """
    raw = presented(request)
    payment = CheckoutPayment.objects.filter(order_ref=(order_ref or "").strip()).first()
    if raw:
        if payment is not None and valid(payment, raw):
            return payment, True
        return None, False
    if payment is not None and legacy_access_enabled():
        return payment, False
    return None, False
