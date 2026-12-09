"""One line-changing operation per line at a time (CTO response §4.1,
Change plan V1.1 B2).

One lock covers SIM type change, plan change and PAC/STAC transfers:

* SIM type and plan changes hold a `LineOperationLock` row while open.
* A number transfer doesn't hold a row: an open `PortRequest` already marks
  the line as busy (add_line keeps its own one-open-transfer rule).

Every path that starts or carries out one of these locks the `Line` row
first (SELECT … FOR UPDATE), so two requests for the same line queue up
instead of racing:

* `acquire` (validation, operations) refuses if another lock is held or a
  transfer is open.
* `verify_held` (execution, operations) re-checks just before a supplier
  action that this operation still holds the lock.
* `blocking_lock` (validation and execution, transfers) is what the add_line
  transfer code calls before it creates or sends a PAC/STAC.

The partial unique constraint on `LineOperationLock` is the final guard if
anything slips past the checks.

Security freeze (CT-004): while a lost / stolen incident is open on the line
(`LineSecurityIncident`), every operation except a SIM replacement is refused
with LINE_SECURITY_HOLD, and transfers are held. The transfer bypass switch
does not lift the freeze. The bar itself never needs the lock.

Conflicts carry a customer-safe reason and a way to get help. The transfer
side can be switched off with LINE_LOCK_ENFORCE_ON_PORTS (rollback).
"""

import logging
from datetime import timedelta

from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.add_line.models import Line, PortRequest
from core.contact import phone as support_phone

from ..models import LineOperationLock, LineSecurityIncident

logger = logging.getLogger("apps.sim_change")

SUPPORT_ROUTE = "You can try again once it has finished, or contact our support team if you need help."

PORT_IN_PROGRESS_MESSAGE = f"A number transfer is in progress on this number. {SUPPORT_ROUTE}"

SECURITY_HOLD = "security_hold"
SECURITY_HOLD_MESSAGE = (
    "Changes to this number are paused while we protect it after a lost or stolen SIM report. "
    f"Please contact us on {support_phone()}."
)


class LineBusy(Exception):
    """The line is in the middle of another operation."""

    def __init__(self, code: str, message: str, operation: str = ""):
        super().__init__(message)
        self.code = code
        self.message = message
        # What is holding the line (a LineOperationLock operation or "port").
        self.operation = operation


_CUSTOMER_LABELS = {
    LineOperationLock.Operation.SIM_TYPE_CHANGE: "SIM type change",
    LineOperationLock.Operation.PLAN_CHANGE: "plan change",
    LineOperationLock.Operation.SIM_REPLACEMENT: "SIM replacement",
    LineOperationLock.Operation.SUSPENSION: "suspension",
    "port": "number transfer",
    SECURITY_HOLD: "security hold",
}


def operation_label(operation: str) -> str:
    """Customer wording for what is holding the line, e.g. "plan change"."""
    return _CUSTOMER_LABELS.get(operation, "change")


def conflict_message(operation: str) -> str:
    return f"A {operation_label(operation)} is already in progress on this number. {SUPPORT_ROUTE}"


def busy_from_lock(lock) -> LineBusy:
    if lock.operation == SECURITY_HOLD:
        return LineBusy("LINE_SECURITY_HOLD", SECURITY_HOLD_MESSAGE, SECURITY_HOLD)
    return LineBusy("LINE_OPERATION_IN_PROGRESS", conflict_message(lock.operation), lock.operation)


class SecurityHold:
    """What `blocking_lock` returns when a security incident freezes the line.

    Looks like a LineOperationLock to the transfer code (`operation`,
    `reference`), so the existing busy / held-transfer paths work unchanged.
    """

    operation = SECURITY_HOLD

    def __init__(self, incident: LineSecurityIncident):
        self.incident = incident
        self.reference = incident.reference


def security_hold(line) -> LineSecurityIncident | None:
    """The open security incident freezing this line, if any."""
    return LineSecurityIncident.objects.filter(
        line=line, status__in=LineSecurityIncident.FREEZING_STATUSES,
    ).first()


def _refuse_if_frozen(line, operation: str):
    if operation == LineOperationLock.Operation.SIM_REPLACEMENT:
        return  # the one thing allowed on a frozen line
    if security_hold(line) is not None:
        raise LineBusy("LINE_SECURITY_HOLD", SECURITY_HOLD_MESSAGE, SECURITY_HOLD)


def ports_enforced() -> bool:
    """Whether transfers must respect the lock (default yes).

    Emergency bypass only (V1.2 §03): LINE_LOCK_ENFORCE_ON_PORTS=False AND
    LINE_LOCK_PORT_BYPASS_INCIDENT set to the incident reference that holds
    the Security / Network Ops authorisation. Without an incident reference
    the switch is ignored and the lock stays on. Every bypass is logged.
    """
    if getattr(settings, "LINE_LOCK_ENFORCE_ON_PORTS", True):
        return True
    incident = (getattr(settings, "LINE_LOCK_PORT_BYPASS_INCIDENT", "") or "").strip()
    if not incident:
        logger.error("LINE_LOCK_ENFORCE_ON_PORTS is off but LINE_LOCK_PORT_BYPASS_INCIDENT is empty: "
                     "the transfer lock check stays ON")
        return True
    logger.warning("Transfer line-lock check BYPASSED under incident %s", incident[:64])
    return False


def lock_line_row(line_id) -> Line:
    """SELECT … FOR UPDATE on the line (no-op lock on SQLite)."""
    return Line.objects.select_for_update().get(pk=line_id)


def current_lock(line) -> LineOperationLock | None:
    return LineOperationLock.objects.filter(line=line, released_at__isnull=True).first()


def open_port_request(line) -> PortRequest | None:
    return line.port_requests.exclude(status__in=PortRequest.TERMINAL_STATUSES).first()


def _require_atomic(name: str):
    if not transaction.get_connection().in_atomic_block:
        raise RuntimeError(f"line_lock.{name} must run inside transaction.atomic()")


def acquire(line, operation: str, reference: str) -> LineOperationLock:
    """Take the line's lock for `operation`. Raises LineBusy if it's taken."""
    _require_atomic("acquire")

    line = lock_line_row(line.pk)
    _refuse_if_frozen(line, operation)
    held = current_lock(line)
    if held is not None:
        if held.operation == operation and held.reference == str(reference):
            return held  # same holder asking again (idempotent)
        raise busy_from_lock(held)
    if open_port_request(line) is not None:
        raise LineBusy("PORT_IN_PROGRESS", PORT_IN_PROGRESS_MESSAGE, "port")

    try:
        with transaction.atomic():
            return LineOperationLock.objects.create(line=line, operation=operation, reference=str(reference))
    except IntegrityError as exc:
        raise LineBusy("LINE_OPERATION_IN_PROGRESS", conflict_message(""), "") from exc


def verify_held(line, operation: str, reference: str) -> LineOperationLock:
    """Execution-path check: this operation must still hold the line's lock.

    Call inside the transaction that records a supplier action. Raises
    LineBusy if the lock was released or taken by something else, or if a
    number transfer has appeared on the line.
    """
    _require_atomic("verify_held")

    line = lock_line_row(line.pk)
    _refuse_if_frozen(line, operation)
    held = current_lock(line)
    if held is None or held.operation != operation or held.reference != str(reference):
        if held is not None:
            raise busy_from_lock(held)
        raise LineBusy(
            "LINE_LOCK_NOT_HELD",
            "This change no longer holds the line, so nothing was sent. Check the line before continuing.",
            operation,
        )
    if open_port_request(line) is not None:
        raise LineBusy("PORT_IN_PROGRESS", PORT_IN_PROGRESS_MESSAGE, "port")
    return held


def blocking_lock(line) -> "LineOperationLock | SecurityHold | None":
    """For the transfer code: the lock that stops a PAC/STAC on this line, if any.

    Locks the line row first, so call it inside the transaction that creates
    or sends the transfer. Returns None when nothing blocks it, or when the
    transfer side is switched off (LINE_LOCK_ENFORCE_ON_PORTS=False). A
    security freeze blocks even then: the bypass is for stuck locks, not for
    a line reported lost or stolen.
    """
    _require_atomic("blocking_lock")
    line = lock_line_row(line.pk)
    incident = security_hold(line)
    if incident is not None:
        return SecurityHold(incident)
    if not ports_enforced():
        return None
    return current_lock(line)


def release(line, reference: str, reason: str = "") -> bool:
    """Release the lock held under `reference`. Returns False if none was held."""
    updated = LineOperationLock.objects.filter(
        line=line, reference=str(reference), released_at__isnull=True,
    ).update(released_at=timezone.now(), release_reason=reason[:64])
    return bool(updated)


# ── Stuck locks (V1.2 §03: safe timeout / recovery) ─────────────────────


def _holder(lock):
    """The change holding the lock, or None if it can't be found."""
    if lock.operation == LineOperationLock.Operation.PLAN_CHANGE:
        from apps.plan_change.models import PlanChangeRequest

        return PlanChangeRequest.objects.filter(reference=lock.reference).first()
    if lock.operation in (LineOperationLock.Operation.SIM_TYPE_CHANGE, LineOperationLock.Operation.SIM_REPLACEMENT):
        from ..models import SimTypeChangeCase

        return SimTypeChangeCase.objects.filter(uuid=lock.reference).first()
    return None


def stuck_reason(lock, now=None) -> str:
    """Why this held lock looks stuck, or "" if it looks fine.

    * Orphaned: the change holding it has finished (or can't be found) but
      the lock was not released.
    * No progress: the holder hasn't moved for LINE_LOCK_STALE_HOURS, except
      a plan change that is simply SCHEDULED for a future effective date.
    """
    from apps.plan_change.models import PlanChangeRequest
    from apps.plan_change.services.gate import uk_today

    from ..models import SimTypeChangeCase

    now = now or timezone.now()
    holder = _holder(lock)
    if holder is None:
        return "the change holding the lock can't be found"
    if isinstance(holder, PlanChangeRequest):
        if holder.is_terminal:
            return f"plan change {holder.reference} has ended ({holder.status}) but still holds the line"
        if holder.status == PlanChangeRequest.Status.SCHEDULED and holder.effective_date > uk_today():
            return ""
    elif isinstance(holder, SimTypeChangeCase) and holder.status in SimTypeChangeCase.TERMINAL_STATUSES:
        what = "SIM replacement" if holder.is_replacement else "SIM type change"
        return f"{what} has ended ({holder.status}) but still holds the line"
    hours = getattr(settings, "LINE_LOCK_STALE_HOURS", 72)
    if holder.updated_at <= now - timedelta(hours=hours):
        return f"no progress for more than {hours} hours"
    return ""


def alert_stuck_locks(now=None) -> int:
    """Alert Operations once per stuck lock. Never releases a lock.

    A stuck lock is resolved by finishing or cancelling its change through
    that change's own queue (which releases it), because the change may
    already have been made with the network. Returns how many were alerted.
    """
    from core.notify import notify_team_of_stuck_lock

    now = now or timezone.now()
    alerted = 0
    for lock in LineOperationLock.objects.filter(released_at__isnull=True, stale_alerted_at__isnull=True) \
            .select_related("line"):
        reason = stuck_reason(lock, now)
        if not reason:
            continue
        claimed = LineOperationLock.objects.filter(pk=lock.pk, stale_alerted_at__isnull=True) \
            .update(stale_alerted_at=now)
        if not claimed:
            continue  # another run alerted it
        held_hours = int((now - lock.acquired_at).total_seconds() // 3600)
        logger.warning("Stuck line lock %s on line %s: %s", lock.reference, lock.line.uuid, reason)
        notify_team_of_stuck_lock(str(lock.line.uuid), f"{operation_label(lock.operation)} ({reason})",
                                  lock.reference, held_hours)
        alerted += 1
    return alerted
