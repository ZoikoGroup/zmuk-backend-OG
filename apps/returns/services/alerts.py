"""Deadline alerts for the returns team (Returns CTO v1.0 §05, Addendum v1.1 Q10).

Deadlines are advisory: an alert asks a person to act, it never refuses or
changes a claim. Run `send_return_deadline_alerts` from cron (hourly).

What is alerted, for OPEN cases only:
    due_soon      a refund deadline Zoiko owes the customer is within
                  RETURNS_DEADLINE_ALERT_DAYS (default 2) days — sent once
    overdue       that deadline has passed and the refund has not succeeded —
                  repeated once per UK day until resolved
    needs_review  a date can't be worked out from the evidence (for example
                  delivery not verified, or a Legal flag) — sent once per rule

A refund deadline stops being alerted once the case's refund has succeeded
(through the refund flow or a checked manual-register entry). "Awaiting goods
back" on a change-of-mind cancellation is normal and is not alerted.

Each alert sent is written to the case's audit trail (ReturnEvent
"deadline_alert") — only after the email went out, so a failed send is
simply retried on the next run. Emails carry references only.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date

from django.conf import settings
from django.utils import timezone

from ..models import ReturnCase, ReturnEvent
from . import deadlines
from .cases import _refresh_deadlines, event

logger = logging.getLogger("apps.returns")

DUE_SOON, OVERDUE, NEEDS_REVIEW = "due_soon", "overdue", "needs_review"
LABELS = {
    "cancellation_refund_due": "Cancellation refund due",
    "rejection_refund_due": "Faulty-goods refund due",
    "cancellation_ends": "Cancellation period end",
    "return_goods_due": "Customer's return of goods due",
    "short_term_reject_ends": "Short-term right to reject ends",
}
AWAITING_GOODS = "cancellation_refund_due"  # needs_review here only means "goods not back yet"


@dataclass
class Alert:
    case: ReturnCase
    kind: str
    rule: str
    due: date | None
    days_left: int | None
    note: str = ""

    @property
    def key(self) -> str:
        # overdue repeats daily; the others are sent once
        suffix = f":{uk_today()}" if self.kind == OVERDUE else ""
        return f"{self.kind}:{self.rule}:{self.due or '-'}{suffix}"

    def line(self) -> str:
        label = LABELS.get(self.rule, self.rule)
        if self.kind == OVERDUE:
            when = f"was due {self.due:%d %b %Y} ({-self.days_left} day(s) overdue)"
        elif self.kind == DUE_SOON:
            when = f"due {self.due:%d %b %Y} ({self.days_left} day(s) left)"
        else:
            when = f"date can't be worked out: {self.note or 'evidence needs review'}"
        return f"- {self.case.reference} (order {self.case.payment.order_ref}): {label} {when}"


def soon_days() -> int:
    return int(getattr(settings, "RETURNS_DEADLINE_ALERT_DAYS", 2))


def uk_today() -> date:
    return timezone.localtime(timezone.now(), deadlines.UK).date()


def alerts_for(case: ReturnCase, today: date | None = None, within: int | None = None) -> list[Alert]:
    """What is worth telling the team about this case today (no side effects)."""
    if case.status in ReturnCase.TERMINAL:
        return []
    today = today or uk_today()
    within = soon_days() if within is None else within
    refunded = case.financial_status == ReturnCase.Financial.SUCCEEDED
    found = []
    for d in deadlines.for_case(case):
        if d.state == deadlines.NEEDS_REVIEW:
            if d.name == AWAITING_GOODS and not d.note.startswith("Legal"):
                continue
            found.append(Alert(case, NEEDS_REVIEW, d.name, None, None, d.note))
            continue
        if d.name not in deadlines.TRADER_OBLIGATIONS or refunded or d.due is None:
            continue
        days_left = (d.due - today).days
        if days_left < 0:
            found.append(Alert(case, OVERDUE, d.name, d.due, days_left))
        elif days_left <= within:
            found.append(Alert(case, DUE_SOON, d.name, d.due, days_left))
    return found


def _already_sent(alert: Alert) -> bool:
    return ReturnEvent.objects.filter(case=alert.case, kind="deadline_alert", detail__key=alert.key).exists()


def collect(today: date | None = None, within: int | None = None, *, refresh: bool = True,
            include_sent: bool = False) -> list[Alert]:
    """New alerts across all open cases. `refresh` also brings each case's queue date up to date
    (evidence such as delivery can change without the case itself changing)."""
    out = []
    qs = ReturnCase.objects.select_related("payment").exclude(status__in=ReturnCase.TERMINAL).order_by("pk")
    for case in qs.iterator(chunk_size=200):
        try:
            if refresh:
                _refresh_deadlines(case)
            for alert in alerts_for(case, today, within):
                if include_sent or not _already_sent(alert):
                    out.append(alert)
        except Exception:  # one bad case must not stop the others
            logger.exception("Deadline alert check failed for %s", case.reference)
    return out


def email_lines(alerts: list[Alert]) -> list[str]:
    lines = ["Returns cases need attention. Statutory dates are advisory: act on them, never refuse a claim "
             "because of them.", ""]
    for kind, title in ((OVERDUE, "OVERDUE refunds"), (DUE_SOON, "Refunds due soon"),
                        (NEEDS_REVIEW, "Deadlines that need a person to review the evidence")):
        group = [a for a in alerts if a.kind == kind]
        if group:
            lines += [f"{title} ({len(group)}):", *[a.line() for a in group], ""]
    lines += ["Open each case in the staff returns queue (or Django admin: Returns > Return cases).",
              "This is an automatic notification from the Zoiko Mobile backend."]
    return lines


def send(alerts: list[Alert]) -> bool:
    """Email the alerts as one message, then record each on its case. Returns True if sent."""
    if not alerts:
        return False
    from core.notify import notify_team_of_return_deadlines

    overdue = sum(1 for a in alerts if a.kind == OVERDUE)
    if not notify_team_of_return_deadlines(email_lines(alerts), overdue=overdue, total=len(alerts)):
        return False
    for alert in alerts:
        event(alert.case, "deadline_alert", role="system", reason=alert.line()[2:], key=alert.key,
              alert=alert.kind, rule=alert.rule, due=alert.due.isoformat() if alert.due else None)
    return True
