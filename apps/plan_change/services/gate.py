"""Feature switch, pilot scope, dry-run mode, errors and UK dates for plan changes.

* PLAN_CHANGE_ENABLED on → "live", but only inside the pilot scope while
  PLAN_CHANGE_PILOT_ONLY is on (the default; CTO V1.2 §05 stage 5, QA-11):
  the account must be in PLAN_CHANGE_PILOT_USER_IDS and the line in
  PLAN_CHANGE_PILOT_LINE_IDS. Default deny: empty lists → nobody, and more
  than PLAN_CHANGE_PILOT_MAX_LINES lines listed → nobody (misconfiguration).
  General release (PLAN_CHANGE_PILOT_ONLY off) is NOT approved.
* Otherwise only staff with `plan_change.dry_run_plan_change` get in, and all
  their quotes and requests are dry runs (V1.1 B4). Everyone else gets
  503 PLAN_CHANGE_UNAVAILABLE so the frontend shows "not available yet".
* A staff permission never turns a dry run into a real change.
"""

import logging
from datetime import datetime, time
from zoneinfo import ZoneInfo

from django.conf import settings
from django.utils import timezone

logger = logging.getLogger("apps.plan_change")

LIVE, DRY_RUN = "live", "dry_run"
DRY_RUN_PERM = "plan_change.dry_run_plan_change"
OPERATE_PERM = "plan_change.operate_plan_change"
BILLING_PERM = "plan_change.approve_plan_change_billing"

UK = ZoneInfo("Europe/London")


class PlanChangeError(Exception):
    def __init__(self, code: str, message: str, http_status: int = 409):
        super().__init__(message)
        self.code = code
        self.message = message
        self.http_status = http_status


def _id_list(name: str) -> set[str]:
    raw = getattr(settings, name, "") or ""
    return {part.strip().lower() for part in str(raw).split(",") if part.strip()}


def in_live_scope(user, line=None) -> bool:
    """May this account (and this line, when given) make a real plan change?

    Server-side, so it holds even if the frontend shows the journey to
    someone else. Line ownership is checked separately by every view.
    """
    if not getattr(settings, "PLAN_CHANGE_ENABLED", False):
        return False
    if not getattr(settings, "PLAN_CHANGE_PILOT_ONLY", True):
        return True
    if user is None or not user.is_authenticated:
        return False
    if str(user.pk) not in _id_list("PLAN_CHANGE_PILOT_USER_IDS"):
        return False
    pilot_lines = _id_list("PLAN_CHANGE_PILOT_LINE_IDS")
    limit = getattr(settings, "PLAN_CHANGE_PILOT_MAX_LINES", 10)
    if len(pilot_lines) > limit:
        logger.error("PLAN_CHANGE_PILOT_LINE_IDS lists %d lines (limit %d): pilot closed to everyone",
                     len(pilot_lines), limit)
        return False
    return line is None or str(line.uuid).lower() in pilot_lines


def mode_for(user, line=None) -> str | None:
    if in_live_scope(user, line):
        return LIVE
    if user is not None and user.is_authenticated and user.has_perm(DRY_RUN_PERM):
        return DRY_RUN
    return None


def require_mode(user, line=None) -> str:
    mode = mode_for(user, line)
    if mode is None:
        raise PlanChangeError("PLAN_CHANGE_UNAVAILABLE", "Changing your plan online isn't available yet.", 503)
    return mode


def uk_today():
    return timezone.now().astimezone(UK).date()


def uk_start_of(day) -> datetime:
    """00:00 UK time on `day`, as an aware datetime."""
    return datetime.combine(day, time.min, tzinfo=UK)


def mask_msisdn(msisdn: str) -> str | None:
    if not msisdn:
        return None
    return "•" * max(len(msisdn) - 3, 0) + msisdn[-3:]
