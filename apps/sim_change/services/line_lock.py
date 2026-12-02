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

Conflicts carry a customer-safe reason and a way to get help. The transfer
side can be switched off with LINE_LOCK_ENFORCE_ON_PORTS (rollback).
"""

from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.add_line.models import Line, PortRequest

from ..models import LineOperationLock

SUPPORT_ROUTE = "You can try again once it has finished, or contact our support team if you need help."

PORT_IN_PROGRESS_MESSAGE = f"A number transfer is in progress on this number. {SUPPORT_ROUTE}"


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
}


def operation_label(operation: str) -> str:
    """Customer wording for what is holding the line, e.g. "plan change"."""
    return _CUSTOMER_LABELS.get(operation, "change")


def conflict_message(operation: str) -> str:
    return f"A {operation_label(operation)} is already in progress on this number. {SUPPORT_ROUTE}"


def busy_from_lock(lock: LineOperationLock) -> LineBusy:
    return LineBusy("LINE_OPERATION_IN_PROGRESS", conflict_message(lock.operation), lock.operation)


def ports_enforced() -> bool:
    """Rollback switch for the transfer side of the lock (default on)."""
    return bool(getattr(settings, "LINE_LOCK_ENFORCE_ON_PORTS", True))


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


def blocking_lock(line) -> LineOperationLock | None:
    """For the transfer code: the lock that stops a PAC/STAC on this line, if any.

    Locks the line row first, so call it inside the transaction that creates
    or sends the transfer. Returns None when nothing blocks it, or when the
    transfer side is switched off (LINE_LOCK_ENFORCE_ON_PORTS=False).
    """
    _require_atomic("blocking_lock")
    if not ports_enforced():
        return None
    line = lock_line_row(line.pk)
    return current_lock(line)


def release(line, reference: str, reason: str = "") -> bool:
    """Release the lock held under `reference`. Returns False if none was held."""
    updated = LineOperationLock.objects.filter(
        line=line, reference=str(reference), released_at__isnull=True,
    ).update(released_at=timezone.now(), release_reason=reason[:64])
    return bool(updated)
