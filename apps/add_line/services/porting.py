"""Switching a number into Zoiko with a PAC or STAC (decisions B7, C12, C14).

* The customer's old provider issues the code; the customer gives it to us.
* It is only sent to Transatel once the new line is ACTIVE. Until then the
  request waits in AWAITING_ACTIVATION.
* Transatel's 201 is PENDING, not accepted. The real outcome arrives as
  events and is applied by `apply_status`, which never moves a request
  backwards (events can arrive late, twice or out of order).
* A failed or invalid code never touches the new line: it keeps working and
  the customer can submit a new code.
* Nothing is sent while ADD_LINE_SUPPLIER_WRITES_ENABLED is off.
* A PAC/STAC lives 30 days (Ofcom). `code_expires_at` is set from when we
  received the code, and `submit` re-checks it every time, so an expired
  code is never sent to Transatel, however long it was held.
* One change per line (Change plan V1.1 B2). A new transfer is refused while
  a SIM type change or plan change holds the line's lock, and `submit`
  re-checks it before sending. A waiting transfer that meets a lock is held,
  never dropped or silently postponed: the reason is recorded, the customer
  is told, Operations are alerted once, and reconcile sends it when the line
  is free. Rollback: LINE_LOCK_ENFORCE_ON_PORTS=False.
"""

import logging
from datetime import timedelta

from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.sims.transatel import TransatelAPIError, TransatelError, get_service

from ..models import Line, PortRequest
from . import audit, pac

logger = logging.getLogger("apps.add_line")

S = PortRequest.Status

# Forward-only progress; anything not listed is a terminal or side state.
_PROGRESS = [
    S.AWAITING_ACTIVATION, S.PENDING, S.ATTACH_REQUESTED, S.ATTACH_RECEIVED,
    S.VALIDATED, S.LOCKED, S.DONE,
]
# Supplier HTTP errors worth retrying; other 4xx mean the request itself is wrong.
_RETRYABLE_HTTP = {401, 408, 409, 423, 429}

# Ofcom: a PAC/STAC is valid for 30 days from issue. We only know when we
# received it, so the code is treated as expired from received date + 30.
CODE_LIFE_DAYS = 30
CODE_EXPIRED_DETAIL = "switch code expired before submission"
LINE_BUSY_CODE = "LINE_OPERATION_IN_PROGRESS"


def _line_lock():
    # Imported lazily: the shared lock lives in apps.sim_change, which itself
    # imports add_line models.
    from apps.sim_change.services import line_lock
    return line_lock


def code_expiry_date(received_at=None):
    """First UK date on which a code received at `received_at` is no longer used."""
    return timezone.localdate(received_at or timezone.now()) + timedelta(days=CODE_LIFE_DAYS)


def code_expired(port: PortRequest, today=None) -> bool:
    expires = port.code_expires_at or code_expiry_date(port.created_at)  # rows from before the field was set
    return (today or timezone.localdate()) >= expires


class PortError(Exception):
    def __init__(self, code: str, message: str, status: int = 400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


def create_request(user, line: Line, *, code_type, code, msisdn, wished_date=None,
                   code_received_at=None) -> PortRequest:
    """`code_received_at`: when the customer gave us the code, if earlier
    than now (a Switch & Save request hands over a code it already held)."""
    if line.status not in (Line.Status.PENDING_ACTIVATION, Line.Status.ACTIVE):
        raise PortError("LINE_NOT_ELIGIBLE", "This line can't receive a number transfer.")

    # The customer picked PAC, STAC or "no switch" at checkout; STAC ends their
    # old contract, so it is only ever sent when they expressly chose it.
    order = getattr(line, "order", None)
    if order and order.switch_choice != code_type.lower():
        raise PortError("SWITCH_NOT_SELECTED",
                        f"You didn't choose a {code_type} switch for this number. Please contact support to change it.")

    try:
        code = pac.normalise_code(code_type, code)
        msisdn = pac.normalise_msisdn(msisdn)
    except pac.PacError as exc:
        raise PortError(exc.code, exc.message)

    if wished_date and wished_date <= timezone.localdate():
        raise PortError("WISHED_DATE_INVALID", "Choose a transfer date in the future.")

    expires = code_expiry_date(code_received_at)
    if timezone.localdate() >= expires:
        raise PortError("CODE_EXPIRED", f"This {code_type} has expired. Please get a new one from your "
                                        "current provider.")

    try:
        encrypted = pac.encrypt(code)
    except pac.PacStorageUnavailable:
        logger.error("PAC_ENCRYPTION_KEY missing/invalid; cannot accept switch codes")
        raise PortError("PORTING_UNAVAILABLE", "Number transfers aren't available right now.", 503)

    try:
        with transaction.atomic():
            # Validation path: lock the line row and refuse while another
            # change holds it (serialises with line_lock.acquire).
            held = _line_lock().blocking_lock(line)
            if held is not None:
                busy = _line_lock().busy_from_lock(held)
                raise PortError(busy.code, busy.message, 409)
            port = PortRequest.objects.create(
                line=line, order=order, code_type=code_type, encrypted_code=encrypted,
                portability_msisdn=msisdn, wished_date=wished_date, code_expires_at=expires,
            )
    except IntegrityError:
        raise PortError("PORT_IN_PROGRESS", "A transfer for this line is already in progress.", 409)

    audit.record("port_requested", line=line, port_request=port, actor=user, after=port.status,
                 code_type=code_type)
    if line.status == Line.Status.ACTIVE:
        submit(port)
        port.refresh_from_db()
    return port


def submit(port: PortRequest) -> PortRequest:
    """Send a waiting request to Transatel, once. Safe to call repeatedly."""
    with transaction.atomic():
        # Lock only this row: FOR UPDATE can't cover the nullable line→sim join.
        port = PortRequest.objects.select_for_update().get(pk=port.pk)
        line = port.line
        if port.status != S.AWAITING_ACTIVATION or line.status != Line.Status.ACTIVE or not line.sim:
            return port
        if code_expired(port):
            # Re-checked on every attempt (held work included): never send a
            # code past its 30-day life. The customer can send a new one.
            _set_status(port, S.ERROR, error={"detail": CODE_EXPIRED_DETAIL})
            return port
        # Execution path: never send while another change holds the line.
        held = _line_lock().blocking_lock(line)
        if held is not None:
            _hold_for_line_operation(port, held)
            return port
        if not settings.ADD_LINE_SUPPLIER_WRITES_ENABLED:
            # Code stays encrypted and waiting; reconcile_port_requests sends it later.
            logger.warning("Port-in held for line %s: ADD_LINE_SUPPLIER_WRITES_ENABLED is off", line.uuid)
            return port
        if not port.encrypted_code:
            # Purged before the line went live (code older than its 30-day life).
            _set_status(port, S.ERROR, error={"detail": "switch code expired before submission"})
            return port

        try:
            code = pac.decrypt(port.encrypted_code)
            data = get_service().request_uk_port_in(
                line.sim.serial_number or line.sim.iccid, port.portability_msisdn,
                port.code_type, code, port.wished_date,
            ) or {}
        except TransatelAPIError as exc:
            error = {"status_code": exc.status_code, "detail": str(exc), "response": exc.response}
            if exc.status_code and 400 <= exc.status_code < 500 and exc.status_code not in _RETRYABLE_HTTP:
                _set_status(port, S.ERROR, error=error)
            else:
                port.last_error = error
                port.save(update_fields=["last_error", "updated_at"])
            logger.warning("Port-in submission failed for line %s: %s", line.uuid, exc)
            return port
        except (TransatelError, pac.PacStorageUnavailable) as exc:
            port.last_error = {"detail": str(exc)}
            port.save(update_fields=["last_error", "updated_at"])
            logger.error("Port-in submission not possible for line %s: %s", line.uuid, exc)
            return port

        port.supplier_transaction_id = str(data.get("transactionId") or "")
        port.submitted_at = timezone.now()
        port.last_error = None
        port.save(update_fields=["supplier_transaction_id", "submitted_at", "last_error", "updated_at"])
        supplier_status = str(data.get("transactionStatus") or S.PENDING).upper()
        _set_status(port, supplier_status if supplier_status in S.values else S.PENDING, source="submit")
    return port


def held_for_line_operation(port: PortRequest) -> bool:
    """True while a waiting transfer is held because the line is busy."""
    return (port.status == S.AWAITING_ACTIVATION
            and isinstance(port.last_error, dict) and port.last_error.get("code") == LINE_BUSY_CODE)


def _hold_for_line_operation(port: PortRequest, lock) -> None:
    """Keep the transfer waiting, visibly: record why and alert Ops once."""
    if held_for_line_operation(port) and port.last_error.get("lock_reference") == lock.reference:
        return  # already recorded and alerted for this lock
    port.last_error = {
        "code": LINE_BUSY_CODE,
        "detail": f"held: {lock.operation} in progress on the line",
        "operation": lock.operation,
        "lock_reference": lock.reference,
    }
    port.save(update_fields=["last_error", "updated_at"])
    audit.record("port_held_line_busy", line=port.line, port_request=port, after=port.status,
                 operation=lock.operation)
    logger.warning("Port-in held for line %s: %s in progress", port.line.uuid, lock.operation)
    transaction.on_commit(lambda: _alert_held(port, lock.operation))


def _alert_held(port: PortRequest, operation: str) -> None:
    from core.notify import notify_team_of_held_transfer

    notify_team_of_held_transfer(
        line_ref=str(port.line.uuid),
        customer_email=port.line.owner.email,
        code_type=port.code_type,
        operation=operation,
    )


def submit_waiting(line: Line):
    """Called when a line goes live: send any request that was waiting for it."""
    for port in line.port_requests.filter(status=S.AWAITING_ACTIVATION):
        submit(port)


def _set_status(port: PortRequest, new_status: str, *, port_date=None, error=None, source="system"):
    before = port.status
    port.status = new_status
    now = timezone.now()
    fields = ["status", "updated_at"]
    if error is not None:
        port.last_error = error
        fields.append("last_error")
    if port_date:
        port.port_date = port_date
        fields.append("port_date")
    stamp = {S.VALIDATED: "validated_at", S.LOCKED: "locked_at", S.DONE: "completed_at"}.get(new_status)
    if stamp:
        setattr(port, stamp, now)
        fields.append(stamp)
    port.save(update_fields=fields)

    if new_status == S.DONE and port.code_type == PortRequest.CodeType.PAC:
        _switch_number(port)
    audit.record("port_status", line=port.line, port_request=port, before=before, after=new_status,
                 source=source)


def _switch_number(port: PortRequest):
    """PAC completed: the ported number replaces the temporary one."""
    line = port.line
    line.original_msisdn = line.original_msisdn or line.current_msisdn
    line.current_msisdn = port.portability_msisdn
    line.save(update_fields=["original_msisdn", "current_msisdn", "updated_at"])
    if line.sim_id:
        line.sim.msisdn = port.portability_msisdn
        line.sim.save(update_fields=["msisdn"])


def apply_status(port: PortRequest, new_status: str, *, port_date=None, source="webhook") -> bool:
    """Apply a supplier status. Returns False if it was stale or unknown."""
    new_status = (new_status or "").upper()
    if new_status not in S.values or new_status == S.AWAITING_ACTIVATION:
        return False
    with transaction.atomic():
        port = PortRequest.objects.select_for_update().get(pk=port.pk)
        if port.is_terminal:
            return False
        if new_status == port.status:
            if port_date and port_date != port.port_date:
                port.port_date = port_date
                port.save(update_fields=["port_date", "updated_at"])
                return True
            return False
        if (new_status in _PROGRESS and port.status in _PROGRESS
                and _PROGRESS.index(new_status) < _PROGRESS.index(port.status)):
            return False  # late or out-of-order event
        _set_status(port, new_status, port_date=port_date, source=source)
    return True
