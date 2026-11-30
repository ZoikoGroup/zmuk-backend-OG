"""eSIM credential and SIM identifier protection (CTO Directive 28 Nov 2026, R1).

* Installable eSIM credentials (activation code, LPA string, SM-DP+ details,
  QR image) never appear in ordinary API responses, logs or console output.
  Customers will retrieve them through the secure, step-up-protected service
  (R2). Until then they arrive by the existing purchase email.
* ICCID / IMSI / MSISDN are shown masked to the minimum needed.
* Orders are returned only to a logged-in customer who owns them, decided on
  the server: the order's account user, or the account's verified email on
  the order. An email address or order reference sent by the browser never
  proves ownership.
* In the Django admin only staff with `sims.view_esim_credentials` see
  credential fields or QR images (served through an authenticated admin view,
  never the public /media/ route).
"""

import re

from django.db.models import Q

PERMISSION = "sims.view_esim_credentials"

CREDENTIAL_FIELDS = ("esim_qr_value", "esim_activation_code", "esim_smdp_address", "esim_matching_id")

# Shown where a customer would previously have found their QR / activation code.
DELIVERY_MESSAGE = (
    "For your security, eSIM installation details are no longer shown here. "
    "Use the setup email we sent you, or contact support if you need help."
)

QR_MEDIA_PREFIX = "esim_qr/"


def can_view_credentials(user) -> bool:
    return bool(user and user.is_authenticated and user.is_staff and user.has_perm(PERMISSION))


def _digits(value) -> str:
    return re.sub(r"\D", "", str(value or ""))


def mask_iccid(value) -> str:
    digits = _digits(value)
    return f"…{digits[-4:]}" if digits else ""


def mask_msisdn(value) -> str:
    digits = _digits(value)
    return f"•••• ••{digits[-4:]}" if len(digits) >= 4 else ""


def mask_identifier(value) -> str:
    """Last 4 characters of an identifier for logs (ICCID, IMSI, MSISDN)."""
    text = str(value or "")
    return f"…{text[-4:]}" if text else "(none)"


def orders_owned_by(user, queryset):
    """The orders in `queryset` that belong to `user` (server-side decision)."""
    if not user or not user.is_authenticated:
        return queryset.none()
    ownership = Q(user_id=str(user.pk))
    email = (user.email or "").strip()
    # Accounts are active only after their email is verified; a blank email
    # would match every order saved without one, so it never counts.
    if email and user.is_active:
        ownership |= Q(email__iexact=email) | Q(billing_email__iexact=email)
    return queryset.filter(ownership)
