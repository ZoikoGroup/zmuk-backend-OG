"""The "your SIM is active" email (CTO ZMUK-ACT-001 D7, A14).

* Triggered by `line_activated`, which fires only when a line becomes ACTIVE
  after a Transatel read-back confirmed the subscriber live (Add a New Number
  fulfilment or the website-checkout read-back). The outbox row is written in
  that same transaction.
* At most one per line, ever (ServiceLiveNotice.line is unique), and sent at
  most once (a row is claimed before sending).
* Only to the account owner's verified email. Never an ICCID, IMSI, QR or
  activation code; the number is masked; a number transfer still in progress
  is never described as complete.
* Off unless ACTIVATION_SERVICE_LIVE_NOTICE_ENABLED; while off, no rows are
  written, so switching it on never sends a backlog of old notices.
"""

import logging
from datetime import timedelta

from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.db.models import F
from django.utils import timezone
from django.utils.html import escape

from apps.add_line.models import PortRequest
from apps.sims.credentials import mask_msisdn

from ..models import ServiceLiveNotice as Notice
from . import background

logger = logging.getLogger("apps.activation")

MAX_ATTEMPTS = 5
STUCK_AFTER = timedelta(hours=1)


def enabled() -> bool:
    return bool(getattr(settings, "ACTIVATION_SERVICE_LIVE_NOTICE_ENABLED", False))


def on_line_activated(sender, line, **kwargs):
    if not enabled():
        return
    notice, created = Notice.objects.get_or_create(line=line)
    if created:
        background.run(send, notice.pk)


def _transfer_open(line) -> bool:
    return PortRequest.objects.filter(line=line).exclude(status__in=PortRequest.TERMINAL_STATUSES).exists()


def _content(line, transfer_open: bool):
    number = mask_msisdn(line.current_msisdn)
    first = f"Your Zoiko SIM{(' for ' + number) if number else ''} is now active on our network."
    paragraphs = [first]
    if transfer_open:
        paragraphs.append("Your number transfer isn't complete yet. You can follow its progress in MyZoiko.")
    if line.sim_id and line.sim.is_esim:
        paragraphs.append("If your eSIM isn't installed on your phone yet, sign in to MyZoiko or contact our "
                          "support team. We never send eSIM set-up codes by email.")
    paragraphs.append("If you didn't expect this message, please contact our support team.")
    text = "Hello,\n\n" + "\n\n".join(paragraphs) + "\n\nZoiko Mobile"
    html = ("<p>Hello,</p>" + "".join(f"<p>{escape(p)}</p>" for p in paragraphs) + "<p>Zoiko Mobile</p>")
    return "Your Zoiko SIM is active", text, html


def send(notice_pk: int) -> str:
    """Send one notice. Returns sent / skipped / failed / not_pending."""
    claimed = Notice.objects.filter(pk=notice_pk, status=Notice.Status.PENDING).update(
        status=Notice.Status.SENDING, claimed_at=timezone.now(), attempts=F("attempts") + 1,
    )
    if not claimed:
        return "not_pending"
    notice = Notice.objects.select_related("line__owner", "line__sim").get(pk=notice_pk)
    owner = notice.line.owner
    email = (owner.email or "").strip() if owner and owner.is_active else ""
    if not email:
        Notice.objects.filter(pk=notice_pk).update(status=Notice.Status.SKIPPED, last_error="no verified contact")
        return "skipped"

    subject, text, html = _content(notice.line, _transfer_open(notice.line))
    try:
        message = EmailMultiAlternatives(
            subject, text, getattr(settings, "DEFAULT_FROM_EMAIL", None) or settings.EMAIL_HOST_USER, [email],
        )
        message.attach_alternative(html, "text/html")
        message.send(fail_silently=False)
    except Exception as exc:
        failed_for_good = notice.attempts >= MAX_ATTEMPTS
        Notice.objects.filter(pk=notice_pk).update(
            status=Notice.Status.FAILED if failed_for_good else Notice.Status.PENDING,
            last_error=type(exc).__name__[:120],
        )
        logger.error("Service-live notice %s not sent: %s", notice_pk, type(exc).__name__)
        return "failed"
    Notice.objects.filter(pk=notice_pk).update(status=Notice.Status.SENT, sent_at=timezone.now(), last_error="")
    return "sent"


def run_pending() -> dict:
    """One run of `manage.py send_service_live_notices`."""
    counts = {"sent": 0, "skipped": 0, "failed": 0, "not_pending": 0, "stuck": 0}
    if not enabled():
        return counts
    # A send that never finished can't be retried safely (it may have gone):
    # flag it for a person instead of risking a second email.
    counts["stuck"] = Notice.objects.filter(
        status=Notice.Status.SENDING, claimed_at__lt=timezone.now() - STUCK_AFTER,
    ).update(status=Notice.Status.FAILED, last_error="send did not finish; check before resending")
    for pk in Notice.objects.filter(status=Notice.Status.PENDING).order_by("created_at").values_list("pk", flat=True):
        counts[send(pk)] += 1
    return counts
