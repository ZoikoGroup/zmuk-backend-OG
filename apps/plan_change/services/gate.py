"""Feature switch, dry-run mode, errors and UK dates for plan changes.

* PLAN_CHANGE_ENABLED on → every customer works "live".
* Off → only staff with `plan_change.dry_run_plan_change` get in, and all
  their quotes and requests are dry runs (V1.1 B4). Everyone else gets
  503 PLAN_CHANGE_UNAVAILABLE so the frontend shows "not available yet".
* A staff permission never turns a dry run into a real change.
"""

from datetime import datetime, time
from zoneinfo import ZoneInfo

from django.conf import settings
from django.utils import timezone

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


def mode_for(user) -> str | None:
    if getattr(settings, "PLAN_CHANGE_ENABLED", False):
        return LIVE
    if user is not None and user.is_authenticated and user.has_perm(DRY_RUN_PERM):
        return DRY_RUN
    return None


def require_mode(user) -> str:
    mode = mode_for(user)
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
