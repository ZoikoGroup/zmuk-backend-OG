"""Lost / stolen SIM: report, emergency bar, restore (CT-004).

CTO Decision v1.1 Q2/Q5 and Final Clarification V1.2 §2–§4:

* Report: the signed-in owner (self-service) or one permitted agent
  (assisted). The report itself authorises the bar: no second approver, no
  password re-entry, no SMS. Anti-abuse: authenticated session, line
  ownership, explicit action (checked by the view), a daily report limit and
  recorded risk signals.
* On report the line is frozen (`line_lock`): only a SIM replacement may run.
  In-flight changes are pre-empted: open SIM cases not yet at the supplier go
  to HOLD_FRAUD; anything already sent, open plan changes and open transfers
  are alerted to Operations to reconcile (never cancelled blindly).
* Bar: Network Ops records the manual Auriga bar (always allowed, it is
  protective; no line lock needed). Only a fresh supplier read showing the
  line barred makes it BARRED. An unclear read or timeout is BAR_UNCONFIRMED;
  an explicit rejection is BAR_FAILED. Neither is retried blindly.
* Restore: never automatic and off by default (SIM_SECURITY_RESTORE_ENABLED).
  Security records a fresh step-up and that the account is recovered; a
  different person authorises; a third person executes; only a fresh read
  showing the line active makes it RESTORED and lifts the freeze.
* Billing is not touched by any of this (V1.2 §3).
* No supplier API writes in Phase 1.

`may_restore(line)` is the shared check for anything that could reactivate a
SIM (F2 recharge, F3 staff reactivation): it refuses while the line is frozen
or its SIM was retired.
"""

import logging
from datetime import timedelta
from ipaddress import ip_address

from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.sims.models import Sim

from ..models import (
    IncidentCommand, LineSecurityIncident, SimTypeChangeCase, StatusSource,
)
from . import line_lock, supplier

logger = logging.getLogger("apps.sim_change")

I = LineSecurityIncident.Status
C = IncidentCommand.Status
OP = IncidentCommand.Operation

PERM = {
    "report": "sim_change.report_security_incident",
    "execute_bar": "sim_change.execute_bar",
    "request_restore": "sim_change.request_restore",
    "authorise_restore": "sim_change.authorise_restore",
    "execute_restore": "sim_change.execute_restore",
}

ALLOWED = {
    I.REPORTED: {I.BAR_PENDING, I.CLOSED},
    I.BAR_PENDING: {I.BARRED, I.BAR_UNCONFIRMED, I.BAR_FAILED},
    I.BAR_UNCONFIRMED: {I.BARRED, I.BAR_FAILED, I.REPORTED},
    I.BAR_FAILED: {I.REPORTED},
    I.BARRED: {I.SWAPPED, I.RESTORE_PENDING},
    I.SWAPPED: {I.RESTORE_PENDING},
    I.RESTORE_PENDING: {I.RESTORED, I.BARRED, I.SWAPPED},
    I.RESTORED: {I.CLOSED},
    I.CLOSED: set(),
}

_STAMPS = {
    I.BAR_PENDING: "bar_sent_at",
    I.BARRED: "barred_at",
    I.SWAPPED: "swapped_at",
    I.RESTORE_PENDING: "restore_requested_at",
    I.RESTORED: "restored_at",
    I.CLOSED: "closed_at",
}


class IncidentError(Exception):
    def __init__(self, code: str, message: str, http_status: int = 409):
        super().__init__(message)
        self.code = code
        self.message = message
        self.http_status = http_status


# ── Settings ─────────────────────────────────────────────────────────────


def barred_statuses() -> set:
    """Supplier statuses that count as barred (Network Ops to confirm, V1.2 Q2)."""
    values = getattr(settings, "SECURITY_BAR_SUPPLIER_STATUSES", ("suspended", "barred"))
    return {str(v).strip().lower() for v in values}


def restore_enabled() -> bool:
    return bool(getattr(settings, "SIM_SECURITY_RESTORE_ENABLED", False))


def step_up_max_age() -> timedelta:
    return timedelta(minutes=int(getattr(settings, "SECURITY_RESTORE_STEP_UP_MINUTES", 30)))


def daily_report_limit() -> int:
    return int(getattr(settings, "SECURITY_REPORT_DAILY_LIMIT", 3))


# ── Helpers ──────────────────────────────────────────────────────────────


def _require(user, key: str):
    if user is None or not user.is_authenticated or not user.is_staff or not user.has_perm(PERM[key]):
        raise IncidentError("PERMISSION_DENIED", "You don't have permission for this step.", 403)


def _lock(incident, expected_version=None) -> LineSecurityIncident:
    incident = LineSecurityIncident.objects.select_for_update().get(pk=incident.pk)
    if expected_version is not None and incident.version != expected_version:
        raise IncidentError("VERSION_CONFLICT", "This incident changed; reload it and try again.")
    return incident


def _move(incident, to_status, *, actor=None, kind="status_change", reason="", detail=None):
    """Change status, bump version, stamp, write the event. Caller holds the row lock."""
    before = incident.status
    if to_status not in ALLOWED[before]:
        raise IncidentError("TRANSITION_NOT_ALLOWED", f"Can't move from {before} to {to_status}.")
    now = timezone.now()
    incident.status = to_status
    incident.version += 1
    stamp = _STAMPS.get(to_status)
    if stamp:
        setattr(incident, stamp, now)
    incident.save()
    _event(incident, kind, actor=actor, before=before, reason=reason, detail=detail)
    if to_status in CUSTOMER_NOTICE:
        _notify_customer(incident, CUSTOMER_NOTICE[to_status])
    return incident


# Customer emails (services.notifications.send_incident), sent after commit.
CUSTOMER_NOTICE = {I.BARRED: "barred", I.RESTORED: "restored"}


def _notify_customer(incident, kind):
    pk = incident.pk

    def send():
        from . import notifications

        try:
            notifications.send_incident(pk, kind)
        except Exception:  # an email must never undo or fail the committed change
            logger.exception("Lost / stolen customer email %s for incident %s failed", kind, pk)

    transaction.on_commit(send)


def _event(incident, kind, *, actor=None, before=None, reason="", detail=None):
    incident.events.create(
        tenant=incident.tenant, actor=actor, kind=kind,
        status_before=incident.status if before is None else before, status_after=incident.status,
        version=incident.version, reason=reason[:255], detail=detail or {},
    )


def _alert(incident, headline, *details):
    from core.notify import notify_team_of_security_incident

    ref, line_ref = incident.reference, str(incident.line.uuid)
    transaction.on_commit(lambda: notify_team_of_security_incident(ref, line_ref, headline, details))


def _open_command(incident, operation=None):
    qs = incident.commands.filter(status__in=IncidentCommand.OPEN_STATUSES)
    if operation:
        qs = qs.filter(operation=operation)
    return qs.first()


def _new_command(incident, operation, authorised_by) -> IncidentCommand:
    attempt = incident.commands.filter(operation=operation).count() + 1
    return IncidentCommand.objects.create(
        tenant=incident.tenant, incident=incident, operation=operation, authorised_by=authorised_by,
        idempotency_key=f"{incident.uuid}:{operation}:{attempt}",
    )


def _risk_signals(request) -> dict:
    if request is None:
        return {}
    raw_ip = (request.META.get("REMOTE_ADDR") or "").strip()
    try:
        ip = str(ip_address(raw_ip))
    except ValueError:
        ip = ""
    return {"ip": ip, "user_agent": (request.META.get("HTTP_USER_AGENT") or "")[:200]}


def _apply_read(incident, read):
    incident.supplier_status = (read.supplier_status or "")[:32]
    incident.supplier_correlation_id = (read.correlation_id or "")[:128]
    incident.supplier_read_at = read.read_at or timezone.now()


def open_incident(line) -> LineSecurityIncident | None:
    return LineSecurityIncident.objects.filter(line=line).exclude(
        status__in=LineSecurityIncident.CLOSED_STATUSES).first()


# ── Report (bar authorised by the report itself) ─────────────────────────


def report(line, *, reported_by, reason: str, channel: str, request=None, note: str = "") -> tuple:
    """Open an incident and its bar work item. Returns (incident, created).

    Self-service: `reported_by` must own the line. Assisted: `reported_by` is a
    staff member with `report_security_incident`. A second report on a line
    that already has an open incident returns that incident (created=False).
    """
    if reason not in LineSecurityIncident.Reason.values:
        raise IncidentError("INVALID_REASON", "Tell us whether the SIM was lost, stolen or used without permission.", 422)
    if channel == LineSecurityIncident.Channel.SELF_SERVICE:
        if reported_by is None or not reported_by.is_authenticated or line.owner_id != reported_by.pk:
            raise IncidentError("LINE_NOT_FOUND", "We couldn't find that line on your account.", 404)
        since = timezone.now() - timedelta(hours=24)
        if LineSecurityIncident.objects.filter(reported_by=reported_by, reported_at__gte=since).count() \
                >= daily_report_limit():
            raise IncidentError(
                "REPORT_LIMIT_REACHED",
                "You've reported several SIMs today. Please contact us on 020 7164 6399 so we can help.", 429,
            )
    elif channel == LineSecurityIncident.Channel.ASSISTED:
        _require(reported_by, "report")
    else:
        raise IncidentError("INVALID_CHANNEL", "Unknown report channel.", 422)

    try:
        with transaction.atomic():
            line = line_lock.lock_line_row(line.pk)
            existing = open_incident(line)
            if existing is not None:
                return existing, False
            incident = LineSecurityIncident.objects.create(
                line=line, owner=line.owner, reported_by=reported_by, report_channel=channel, reason=reason,
                reported_sim=line.sim, risk_signals=_risk_signals(request),
            )
            _event(incident, "reported", actor=reported_by, before="", reason=note,
                   detail={"channel": channel, "reason": reason})
            command = _new_command(incident, OP.SECURITY_BAR, authorised_by=reported_by)
            _event(incident, "bar_authorised", actor=reported_by, detail={"command": str(command.uuid)})
            preempted = _preempt(incident, actor=reported_by)
            _notify_customer(incident, "reported")
            _alert(incident, f"Emergency bar needed: SIM reported {reason.replace('_', ' ')}",
                   "Carry out the bar in Auriga now, then record it on the incident.",
                   *preempted)
    except IntegrityError:
        # A concurrent report won the race; return the one that exists.
        existing = open_incident(line)
        if existing is None:
            raise
        return existing, False
    return incident, True


def _preempt(incident, actor) -> list:
    """Stop or flag everything else on the line. Returns alert lines.

    The bar never waits for these: they are pre-empted, not consulted.
    """
    from apps.add_line.models import PortRequest
    from apps.plan_change.models import PlanChangeRequest

    from . import transitions

    S = SimTypeChangeCase.Status
    notes = []
    for case in SimTypeChangeCase.objects.filter(line=incident.line).exclude(
            status__in=SimTypeChangeCase.TERMINAL_STATUSES):
        command = case.commands.filter(status__in=("SENT", "UNKNOWN")).first()
        if command is not None or case.status in (S.SWAP_IN_PROGRESS, S.SUPPLIER_BINDING_CONFIRMED,
                                                  S.SERVICE_READY, S.RECONCILIATION_REQUIRED):
            notes.append(f"SIM case {case.uuid} is already at the network ({case.status}): reconcile it.")
            _event(incident, "preempt_alerted", actor=actor, detail={"sim_case": str(case.uuid)})
            continue
        if case.status != S.HOLD_FRAUD:
            transitions.transition(
                case, S.HOLD_FRAUD, source=StatusSource.SYSTEM, actor=actor, actor_role="security_incident",
                reason=f"Line reported {incident.reason} ({incident.reference})",
                detail={"incident": incident.reference},
            )
        _event(incident, "preempt_held", actor=actor, detail={"sim_case": str(case.uuid)})
        notes.append(f"SIM case {case.uuid} put on hold.")
    for change in PlanChangeRequest.objects.filter(line=incident.line).exclude(status__in=PlanChangeRequest.TERMINAL):
        notes.append(f"Plan change {change.reference} is open ({change.status}): pause or reconcile it.")
        _event(incident, "preempt_alerted", actor=actor, detail={"plan_change": change.reference})
    for port in PortRequest.objects.filter(line=incident.line).exclude(status__in=PortRequest.TERMINAL_STATUSES):
        notes.append(f"Number transfer {port.uuid} is open ({port.status}): it is now held; review it.")
        _event(incident, "preempt_alerted", actor=actor, detail={"port": str(port.uuid)})
    return notes


def withdraw(incident, *, actor, reason: str) -> LineSecurityIncident:
    """Close a report before any bar was sent (staff only, e.g. SIM found at once)."""
    _require(actor, "report")
    if not reason.strip():
        raise IncidentError("REASON_REQUIRED", "Say why the report is withdrawn.", 422)
    with transaction.atomic():
        incident = _lock(incident)
        if incident.status != I.REPORTED or incident.commands.filter(status__in=(C.SENT, C.UNKNOWN)).exists():
            raise IncidentError("BAR_ALREADY_SENT", "The bar was already sent; it can only be lifted by a restore.")
        incident.commands.filter(status=C.PENDING).update(status=C.CANCELLED, updated_at=timezone.now())
        return _move(incident, I.CLOSED, actor=actor, kind="withdrawn", reason=reason)


# ── Bar ──────────────────────────────────────────────────────────────────


def record_bar_execution(incident, *, executor, ticket_reference: str, correlation_id: str = "") -> LineSecurityIncident:
    """Network Ops: the bar was carried out in Auriga. Always allowed (protective)."""
    _require(executor, "execute_bar")
    if not ticket_reference.strip():
        raise IncidentError("TICKET_REQUIRED", "Enter the Auriga / Ops ticket reference.", 422)
    with transaction.atomic():
        incident = _lock(incident)
        command = _open_command(incident, OP.SECURITY_BAR)
        if incident.status != I.REPORTED or command is None or command.status != C.PENDING:
            raise IncidentError("NO_BAR_PENDING", "There is no bar waiting to be carried out on this incident.")
        command.status = C.SENT
        command.executed_by = executor
        command.executed_at = timezone.now()
        command.ticket_reference = ticket_reference.strip()[:64]
        command.correlation_id = correlation_id.strip()[:128]
        command.save()
        return _move(incident, I.BAR_PENDING, actor=executor, kind="bar_executed",
                     detail={"command": str(command.uuid), "ticket": command.ticket_reference})


def confirm_bar(incident, *, actor=None, read=None) -> LineSecurityIncident:
    """Fresh supplier read after the bar. BARRED only if the read proves it."""
    read = read or supplier.read_line(incident.line)
    with transaction.atomic():
        incident = _lock(incident)
        if incident.status not in (I.BAR_PENDING, I.BAR_UNCONFIRMED):
            raise IncidentError("NO_BAR_TO_CONFIRM", "This incident has no bar waiting for confirmation.")
        command = _open_command(incident, OP.SECURITY_BAR)
        _apply_read(incident, read)
        barred = read.ok and read.msisdn_matches and (read.supplier_status or "").strip().lower() in barred_statuses()
        if barred:
            if command is not None:
                command.status = C.ACKNOWLEDGED
                command.acknowledged_at = timezone.now()
                command.save(update_fields=["status", "acknowledged_at", "updated_at"])
            return _move(incident, I.BARRED, actor=actor, kind="bar_confirmed",
                         detail={"supplier_status": incident.supplier_status,
                                 "correlation_id": incident.supplier_correlation_id})
        if command is not None and command.status == C.SENT:
            command.status = C.UNKNOWN
            command.last_error = {"supplier_ok": read.ok, "supplier_status": incident.supplier_status}
            command.save(update_fields=["status", "last_error", "updated_at"])
        if incident.status == I.BAR_UNCONFIRMED:
            incident.save()
            _event(incident, "bar_still_unconfirmed", actor=actor,
                   detail={"supplier_ok": read.ok, "supplier_status": incident.supplier_status})
            return incident
        _alert(incident, "Emergency bar NOT confirmed by the network",
               f"Supplier read ok: {read.ok}; status: {incident.supplier_status or 'unknown'}.",
               "Check the line in Auriga. Do not send the bar again until you know whether it was applied.")
        return _move(incident, I.BAR_UNCONFIRMED, actor=actor, kind="bar_unconfirmed",
                     detail={"supplier_ok": read.ok, "supplier_status": incident.supplier_status})


def record_bar_failure(incident, *, executor, reason: str) -> LineSecurityIncident:
    """Network Ops: the network explicitly rejected the bar."""
    _require(executor, "execute_bar")
    if not reason.strip():
        raise IncidentError("REASON_REQUIRED", "Say what the network returned.", 422)
    with transaction.atomic():
        incident = _lock(incident)
        if incident.status not in (I.BAR_PENDING, I.BAR_UNCONFIRMED):
            raise IncidentError("NO_BAR_SENT", "There is no sent bar on this incident.")
        command = _open_command(incident, OP.SECURITY_BAR)
        if command is not None:
            command.status = C.FAILED
            command.last_error = {"reason": reason[:255]}
            command.save(update_fields=["status", "last_error", "updated_at"])
        _alert(incident, "Emergency bar REJECTED by the network", f"Reason: {reason}",
               "Recover the bar by hand (staffed), then retry it from the incident.")
        return _move(incident, I.BAR_FAILED, actor=executor, kind="bar_failed", reason=reason)


def retry_bar(incident, *, actor, reason: str) -> LineSecurityIncident:
    """Start a new bar after a rejection, or after reconciliation showed the
    first bar was not applied. Needs a reason; never automatic."""
    _require(actor, "report")
    if not reason.strip():
        raise IncidentError("REASON_REQUIRED", "Say why the bar is being sent again.", 422)
    with transaction.atomic():
        incident = _lock(incident)
        if incident.status not in (I.BAR_FAILED, I.BAR_UNCONFIRMED):
            raise IncidentError("RETRY_NOT_ALLOWED", "A bar can only be retried after it failed or was not confirmed.")
        # The earlier command is closed: rejected (FAILED) or shown not applied.
        incident.commands.filter(operation=OP.SECURITY_BAR, status__in=IncidentCommand.OPEN_STATUSES).update(
            status=C.FAILED, last_error={"reason": "superseded by retry"}, updated_at=timezone.now())
        command = _new_command(incident, OP.SECURITY_BAR, authorised_by=actor)
        _alert(incident, "Emergency bar to carry out again", f"Reason: {reason}")
        return _move(incident, I.REPORTED, actor=actor, kind="bar_retried", reason=reason,
                     detail={"command": str(command.uuid)})


# ── Replacement hook ─────────────────────────────────────────────────────


def on_replacement_bound(case) -> None:
    """A replacement SIM is confirmed bound on a barred line: record SWAPPED.

    Never lifts the bar: service on the new SIM still needs the restore steps.
    Called inside the transition's transaction.
    """
    incident = LineSecurityIncident.objects.select_for_update().filter(
        line=case.line, status=I.BARRED).first()
    if incident is None:
        return
    if incident.replacement_case_id is None:
        incident.replacement_case = case
    _move(incident, I.SWAPPED, kind="replacement_bound", detail={"sim_case": str(case.uuid)})


# ── Restore (three people + fresh read) ──────────────────────────────────


def request_restore(incident, *, actor, method: str, policy_version: str, external_reference: str,
                    account_recovered: bool, reason: str) -> LineSecurityIncident:
    """Security: fresh step-up done and the account is back under the owner's control."""
    _require(actor, "request_restore")
    if not restore_enabled():
        raise IncidentError("RESTORE_DISABLED", "Restores are switched off.", 403)
    if not account_recovered:
        raise IncidentError("ACCOUNT_NOT_RECOVERED", "Confirm the account is recovered before a restore.", 422)
    if not (method.strip() and policy_version.strip() and external_reference.strip() and reason.strip()):
        raise IncidentError("STEP_UP_REQUIRED", "Record the step-up method, policy version, reference and reason.", 422)
    with transaction.atomic():
        incident = _lock(incident)
        if incident.status not in (I.BARRED, I.SWAPPED):
            raise IncidentError("RESTORE_NOT_ALLOWED", "Only a confirmed bar can be restored.")
        if incident.status == I.SWAPPED:
            case = incident.replacement_case
            if case is None or case.binding_confirmed_at is None:
                raise IncidentError("REPLACEMENT_NOT_BOUND", "The replacement SIM isn't confirmed on the line yet.")
        elif SimTypeChangeCase.objects.filter(line=incident.line, case_kind="REPLACEMENT").exclude(
                status__in=SimTypeChangeCase.TERMINAL_STATUSES).exists():
            raise IncidentError("REPLACEMENT_IN_PROGRESS",
                                "A replacement SIM is in progress; finish or cancel it before restoring the old SIM.")
        incident.restore_requested_by = actor
        incident.restore_from_status = incident.status
        incident.restore_step_up = {
            "method": method.strip()[:32], "policy_version": policy_version.strip()[:32],
            "reference": external_reference.strip()[:128], "verified_at": timezone.now().isoformat(),
        }
        return _move(incident, I.RESTORE_PENDING, actor=actor, kind="restore_requested", reason=reason,
                     detail={"method": incident.restore_step_up["method"],
                             "policy_version": incident.restore_step_up["policy_version"]})


def _step_up_fresh(incident) -> bool:
    verified_at = (incident.restore_step_up or {}).get("verified_at")
    if not verified_at:
        return False
    from django.utils.dateparse import parse_datetime

    when = parse_datetime(verified_at)
    return when is not None and timezone.now() - when <= step_up_max_age()


def authorise_restore(incident, *, authoriser) -> IncidentCommand:
    """Second person: authorise the restore work item."""
    _require(authoriser, "authorise_restore")
    if not restore_enabled():
        raise IncidentError("RESTORE_DISABLED", "Restores are switched off.", 403)
    with transaction.atomic():
        incident = _lock(incident)
        if incident.status != I.RESTORE_PENDING:
            raise IncidentError("NO_RESTORE_REQUESTED", "No restore has been requested on this incident.")
        if authoriser.pk == incident.restore_requested_by_id:
            raise IncidentError("SAME_PERSON", "The person who requested the restore can't authorise it.", 403)
        if not _step_up_fresh(incident):
            raise IncidentError("STEP_UP_EXPIRED", "The customer's verification is too old; verify them again.")
        if _open_command(incident) is not None:
            raise IncidentError("COMMAND_OPEN", "A supplier action is already open on this incident.")
        command = _new_command(incident, OP.SECURITY_RESTORE, authorised_by=authoriser)
        _event(incident, "restore_authorised", actor=authoriser, detail={"command": str(command.uuid)})
        return command


def record_restore_execution(incident, *, executor, ticket_reference: str, correlation_id: str = "") -> IncidentCommand:
    """Third person: the restore was carried out in Auriga."""
    _require(executor, "execute_restore")
    if not restore_enabled():
        raise IncidentError("RESTORE_DISABLED", "Restores are switched off.", 403)
    if not ticket_reference.strip():
        raise IncidentError("TICKET_REQUIRED", "Enter the Auriga / Ops ticket reference.", 422)
    with transaction.atomic():
        incident = _lock(incident)
        command = _open_command(incident, OP.SECURITY_RESTORE)
        if incident.status != I.RESTORE_PENDING or command is None or command.status != C.PENDING:
            raise IncidentError("NO_RESTORE_AUTHORISED", "There is no authorised restore to carry out.")
        if executor.pk in (command.authorised_by_id, incident.restore_requested_by_id):
            raise IncidentError("SAME_PERSON", "The restore must be carried out by a third person.", 403)
        command.status = C.SENT
        command.executed_by = executor
        command.executed_at = timezone.now()
        command.ticket_reference = ticket_reference.strip()[:64]
        command.correlation_id = correlation_id.strip()[:128]
        command.save()
        _event(incident, "restore_executed", actor=executor,
               detail={"command": str(command.uuid), "ticket": command.ticket_reference})
        return command


def confirm_restore(incident, *, actor=None, read=None) -> LineSecurityIncident:
    """Fresh supplier read after the restore. RESTORED (freeze lifted) only if active."""
    read = read or supplier.read_line(incident.line)
    with transaction.atomic():
        incident = _lock(incident)
        command = _open_command(incident, OP.SECURITY_RESTORE)
        if incident.status != I.RESTORE_PENDING or command is None or command.status not in (C.SENT, C.UNKNOWN):
            raise IncidentError("NO_RESTORE_TO_CONFIRM", "There is no executed restore to confirm.")
        _apply_read(incident, read)
        if read.ok and read.msisdn_matches and read.active:
            command.status = C.ACKNOWLEDGED
            command.acknowledged_at = timezone.now()
            command.save(update_fields=["status", "acknowledged_at", "updated_at"])
            return _move(incident, I.RESTORED, actor=actor, kind="restore_confirmed",
                         detail={"supplier_status": incident.supplier_status,
                                 "correlation_id": incident.supplier_correlation_id})
        first_time = command.status == C.SENT
        command.status = C.UNKNOWN
        command.last_error = {"supplier_ok": read.ok, "supplier_status": incident.supplier_status}
        command.save(update_fields=["status", "last_error", "updated_at"])
        incident.save()
        _event(incident, "restore_unconfirmed", actor=actor,
               detail={"supplier_ok": read.ok, "supplier_status": incident.supplier_status})
        if first_time:
            _alert(incident, "Restore NOT confirmed by the network",
                   f"Supplier read ok: {read.ok}; status: {incident.supplier_status or 'unknown'}.",
                   "The line stays frozen. Check it in Auriga before doing anything else.")
        return incident


def cancel_restore(incident, *, actor, reason: str) -> LineSecurityIncident:
    """Abandon a restore that has not been carried out; the bar stays."""
    _require(actor, "request_restore")
    if not reason.strip():
        raise IncidentError("REASON_REQUIRED", "Say why the restore is cancelled.", 422)
    with transaction.atomic():
        incident = _lock(incident)
        if incident.status != I.RESTORE_PENDING:
            raise IncidentError("NO_RESTORE_REQUESTED", "No restore has been requested on this incident.")
        if incident.commands.filter(operation=OP.SECURITY_RESTORE, status__in=(C.SENT, C.UNKNOWN)).exists():
            raise IncidentError("RESTORE_ALREADY_SENT", "The restore was already carried out; confirm it with a read.")
        incident.commands.filter(operation=OP.SECURITY_RESTORE, status=C.PENDING).update(
            status=C.CANCELLED, updated_at=timezone.now())
        back_to = incident.restore_from_status or I.BARRED
        incident.restore_from_status = ""
        incident.restore_step_up = {}
        return _move(incident, back_to, actor=actor, kind="restore_cancelled", reason=reason)


def close(incident, *, actor, reason: str = "") -> LineSecurityIncident:
    _require(actor, "request_restore")
    with transaction.atomic():
        incident = _lock(incident)
        if incident.status != I.RESTORED:
            raise IncidentError("CLOSE_NOT_ALLOWED", "Only a restored incident can be closed.")
        return _move(incident, I.CLOSED, actor=actor, kind="closed", reason=reason)


# ── Shared reactivation guard (F2 / F3) ──────────────────────────────────


def restore_blockers(line) -> list:
    """Why nothing may reactivate this line's SIM right now (empty = allowed)."""
    blockers = []
    if line_lock.security_hold(line) is not None:
        blockers.append("LINE_SECURITY_HOLD")
    sim = line.sim
    if sim is None:
        blockers.append("NO_SIM_ON_LINE")
    elif sim.inventory == Sim.Inventory.RETIRED:
        blockers.append("SIM_RETIRED")
    return blockers


def may_restore(line) -> bool:
    return not restore_blockers(line)
