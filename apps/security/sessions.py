"""Sign an account out of every device (CT-004 CTO V1.2 §7, Q4).

Login uses Django REST Framework's TokenAuthentication: one token per
account, shared by every device and looked up in the database on every
request. Deleting the account's token rows therefore signs it out
everywhere immediately, including sessions started with Google sign-in.
The Google account itself is not touched.

Used by:
* the customer's "sign out all devices" action (`POST /api/accounts/sign-out-all/`);
* password reset (a thief who is signed in must not stay signed in);
* Security staff, through Django admin (Security > Sign-out records > Add).

Never make an urgent SIM bar wait for this (V1.2 §7 release rule).
"""

import ipaddress
import logging

from django.conf import settings
from django.core.mail import EmailMessage
from django.db import transaction
from rest_framework.authtoken.models import Token

from .models import SessionRevocation

logger = logging.getLogger("apps.security")

Source = SessionRevocation.Source

DEFAULT_CONTACT_URL = "https://zoikomobile.co.uk/contact-us"

_WHY = {
    Source.CUSTOMER: "you asked us to sign you out of all devices",
    Source.PASSWORD_RESET: "your password was reset",
    Source.SECURITY_STAFF: "our security team signed you out to protect your account",
}


def _client_ip(request):
    if request is None:
        return None
    forwarded = request.META.get("HTTP_X_FORWARDED_FOR", "")
    raw = (forwarded.split(",")[0].strip() if forwarded else request.META.get("REMOTE_ADDR")) or ""
    try:
        return str(ipaddress.ip_address(raw))
    except ValueError:
        return None


def _user_agent(request) -> str:
    if request is None:
        return ""
    return " ".join(str(request.META.get("HTTP_USER_AGENT", "")).split())[:200]


def sign_out_everywhere(user, *, source: str, actor=None, reason: str = "", request=None,
                        record: SessionRevocation | None = None, notify: bool = True) -> SessionRevocation:
    """Delete every login token of `user` and record it. Returns the record.

    `record` lets Django admin pass the unsaved row it built from its form.
    The customer email is sent after the database commit and never raises.
    """
    record = record or SessionRevocation()
    with transaction.atomic():
        deleted, _ = Token.objects.filter(user=user).delete()
        record.user = user
        record.source = source
        record.actor = actor
        record.reason = (reason or record.reason or "").strip()[:2000]
        record.tokens_revoked = min(deleted, 32767)
        record.ip_address = _client_ip(request)
        record.user_agent = _user_agent(request)
        record.save()
    logger.info("Signed out everywhere: user %s, source %s, %s token(s)", user.pk, source, deleted)

    if notify:
        transaction.on_commit(lambda: _notify_customer(record.pk))
    return record


def _notify_customer(record_id) -> None:
    """Tell the customer on their existing email. Best effort, never raises."""
    try:
        record = SessionRevocation.objects.select_related("user").get(pk=record_id)
        email = (record.user.email or "").strip()
        if not email:
            return
        contact = getattr(settings, "SUPPORT_CONTACT_URL", "") or DEFAULT_CONTACT_URL
        name = (record.user.first_name or "").strip() or "there"
        body = "\n".join([
            f"Hello {name},",
            "",
            f"We have signed your Zoiko Mobile account out of all devices because {_WHY.get(record.source, 'of a security action')}.",
            "",
            "To use your account again, simply sign in again.",
            "",
            "If you did not expect this, someone else may have access to your account. Please contact us "
            f"straight away using the Contact Us page: {contact}",
            "",
            "Zoiko Mobile",
        ])
        from_email = getattr(settings, "DEFAULT_FROM_EMAIL", None) or "noreply@zoikomobile.co.uk"
        EmailMessage(
            subject="You've been signed out of Zoiko Mobile on all devices",
            body=body, from_email=from_email, to=[email],
        ).send(fail_silently=False)
        SessionRevocation.objects.filter(pk=record_id).update(customer_notified=True)
    except Exception:
        logger.exception("Could not send the sign-out email for record %s", record_id)
