"""Lost / stolen SIM: report, emergency bar, restore (CT-004).

CTO Decision v1.1 Q2/Q5, Final Clarification V1.2 §2–§4 and the Lost SIM
Engineering Handoff (9 Dec 2026):

* Report: one permitted agent (assisted) or, only when
  SIM_SECURITY_SELF_REPORT_ENABLED is on, the signed-in owner. Urgent
  self-service stays off until its release gates pass; customers are sent to
  our team instead (ASSISTED_ONLY). The report itself authorises the bar: no
  second approver, no password re-entry, no SMS. Anti-abuse: authenticated
  session, ownership, explicit action (checked by the view), a daily limit
  and recorded risk signals. An unusual session is flagged to Security
  without dropping the report.
* REPORTED carries no supplier command (G9): the line is frozen, other work
  is pre-empted and Network Ops are alerted at once, but the bar work item
  (`IncidentCommand`) is created only when they record the Auriga bar.
* On report the line is frozen (`line_lock`): only a SIM replacement may run.
  In-flight changes are pre-empted: open SIM cases not yet at the supplier go
  to HOLD_FRAUD; anything already sent, open plan changes and open transfers
  are alerted to Operations to reconcile (never cancelled blindly).
* Bar: Network Ops record the manual Auriga bar and what the line looked like
  just before it. BARRED needs a fresh supplier read of the same SIM and
  subscriber showing a bar (every read is kept as `IncidentSupplierRead`).
  "Suspended" counts only if the line was active both when reported and just
  before the bar, so a suspension for another reason never reads as our bar.
  A refusal, timeout, stale or mismatched read or unknown outcome is
  BAR_UNCONFIRMED: alert, reconcile with a read, then an authorised retry.
  An older read never overrides a newer one.
* Restore: never automatic and off by default (SIM_SECURITY_RESTORE_ENABLED).
  Security records a fresh step-up and that the account is recovered; a
  different person authorises; a third person executes; only a fresh read of
  the right SIM and subscriber showing it active makes it RESTORED.
* Billing is not touched by any of this (V1.2 §3).
* No supplier API writes in Phase 1.

`may_restore(line)` refuses a restore while the line is frozen or its SIM was
retired. `reactivation_blockers(sim_serial=, msisdn=)` is the same check by
SIM serial or number, for code that has no line in hand: F2 recharge and F3
staff reactivation (G8).
"""

import logging
from datetime import timedelta
from ipaddress import ip_address

from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.security.models import AccountSecurityEvent
from apps.security.services import recent_changes
from apps.sims.models import Sim

from ..models import (
    IncidentCommand, IncidentSupplierRead, LineSecurityIncident, SimTypeChangeCase, StatusSource,
)
from . import line_lock, supplier

logger = logging.getLogger("apps.sim_change")

I = LineSecurityIncident.Status
C = IncidentCommand.Status
OP = IncidentCommand.Operation
LS = LineSecurityIncident.LineState
P = IncidentSupplierRead.Purpose
NS = LineSecurityIncident.NewSimState

PERM = {
    "report": "sim_change.report_security_incident",
    "execute_bar": "sim_change.execute_bar",
    "request_restore": "sim_change.request_restore",
    "authorise_restore": "sim_change.authorise_restore",
    "execute_restore": "sim_change.execute_restore",
}

ALLOWED = {
    I.REPORTED: {I.BAR_PENDING, I.CLOSED},
    I.BAR_PENDING: {I.BARRED, I.BAR_UNCONFIRMED},
    I.BAR_UNCONFIRMED: {I.BARRED, I.REPORTED},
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

# Why a read wasn't enough (IncidentSupplierRead.problems), for staff.
PROBLEMS = {
    "SUPPLIER_UNAVAILABLE": "The supplier couldn't be read.",
    "READ_NOT_FRESH": "The read is too old, or older than the Auriga action.",
    "SIM_MISMATCH": "The SIM read isn't the SIM this incident is about.",
    "NUMBER_MISMATCH": "The supplier shows a different number on the SIM.",
    "SUBSCRIBER_MISMATCH": "The supplier subscriber isn't the one we hold for the line.",
    "NOT_BARRED": "The supplier status isn't a bar.",
    "SUSPENSION_NOT_PROVEN_OURS": "The line shows suspended, but it wasn't shown active before the report "
                                  "and the bar, so the suspension may not be our bar.",
    "NOT_ACTIVE": "The supplier doesn't show the line active.",
    "NEW_SIM_ACTIVE": "The replacement SIM is active after the swap: the bar didn't carry over. "
                      "Check with Network Ops and bar it if the account isn't recovered.",
    "NEW_SIM_STATE_UNKNOWN": "The replacement SIM's state after the swap couldn't be read. Check the bar.",
}

# Unusual-session signals (G6), self-service reports only. Flag, never block.
SESSION_REVIEW = {
    "RECENT_PASSWORD_OR_EMAIL_CHANGE": "Password or email changed in the last 24 hours",
    "ACCOUNT_UNDER_REVIEW": "Account under review or held for fraud",
    "REPEAT_REPORTS": "More than one lost / stolen report from this account in 24 hours",
    "SAME_DEVICE_OTHER_ACCOUNTS": "The same IP address reported lines on other accounts in 24 hours",
    "NEW_SESSION": "The login is only minutes old",
}


class IncidentError(Exception):
    def __init__(self, code: str, message: str, http_status: int = 409):
        super().__init__(message)
        self.code = code
        self.message = message
        self.http_status = http_status


# ── Settings ─────────────────────────────────────────────────────────────


def _status_set(name, default) -> set:
    return {str(v).strip().lower() for v in getattr(settings, name, default) if str(v).strip()}


def barred_statuses() -> set:
    """Supplier statuses that prove a bar on their own."""
    return _status_set("SECURITY_BAR_SUPPLIER_STATUSES", ("barred",))


def suspended_statuses() -> set:
    """Statuses that prove our bar only if the line was active before it."""
    return _status_set("SECURITY_BAR_SUSPENDED_STATUSES", ("suspended",))


def blocking_statuses() -> set:
    """Every supplier status that means the SIM can't be used."""
    return barred_statuses() | suspended_statuses()


def self_report_enabled() -> bool:
    return bool(getattr(settings, "SIM_SECURITY_SELF_REPORT_ENABLED", False))


def restore_enabled() -> bool:
    return bool(getattr(settings, "SIM_SECURITY_RESTORE_ENABLED", False))


def step_up_max_age() -> timedelta:
    return timedelta(minutes=int(getattr(settings, "SECURITY_RESTORE_STEP_UP_MINUTES", 30)))


def read_max_age() -> timedelta:
    return timedelta(minutes=int(getattr(settings, "SECURITY_BAR_READ_MAX_AGE_MINUTES", 5)))


def new_session_window() -> timedelta:
    return timedelta(minutes=int(getattr(settings, "SECURITY_NEW_SESSION_MINUTES", 15)))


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
# Nothing is sent for an unconfirmed or refused bar (no success notification).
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


def _bar_authoriser(incident):
    """Who authorised the bar now being carried out: the reporter, or whoever retried it."""
    event = incident.events.filter(kind__in=("bar_authorised", "bar_retried")).order_by("-created_at", "-id").first()
    return (event.actor if event is not None and event.actor_id else None) or incident.reported_by


def _risk_signals(request) -> dict:
    if request is None:
        return {}
    raw_ip = (request.META.get("REMOTE_ADDR") or "").strip()
    try:
        ip = str(ip_address(raw_ip))
    except ValueError:
        ip = ""
    return {"ip": ip, "user_agent": (request.META.get("HTTP_USER_AGENT") or "")[:200]}


def open_incident(line) -> LineSecurityIncident | None:
    return LineSecurityIncident.objects.filter(line=line).exclude(
        status__in=LineSecurityIncident.CLOSED_STATUSES).first()


# ── Supplier reads as evidence (G5) ──────────────────────────────────────


def _expected_sim_id(incident, purpose):
    """The SIM a read must be of: the reported SIM for the bar; for a restore
    after a replacement was bound, the replacement SIM."""
    if purpose == P.RESTORE and incident.restore_from_status == I.SWAPPED and incident.replacement_case_id:
        return incident.replacement_case.new_sim_id
    return incident.reported_sim_id


def _judge(incident, read, purpose, *, not_before=None, allow_unproven_suspension=False) -> tuple:
    """(problems, sim_ok, subscriber_ok, basis) for one read."""
    problems = []
    line = incident.line
    if not read.ok:
        problems.append("SUPPLIER_UNAVAILABLE")
    now = timezone.now()
    if read.read_at is None or now - read.read_at > read_max_age() or (
            not_before is not None and read.read_at < not_before):
        problems.append("READ_NOT_FRESH")
    expected = _expected_sim_id(incident, purpose)
    sim_ok = expected is not None and read.sim_id == expected and line.sim_id == expected
    if not sim_ok:
        problems.append("SIM_MISMATCH")
    if read.ok and not read.msisdn_matches:
        problems.append("NUMBER_MISMATCH")
    if line.supplier_subscriber_id:
        basis = "subscriber_id"
        subscriber_ok = bool(read.subscriber_id) and read.subscriber_id == line.supplier_subscriber_id
    else:
        basis = "msisdn"
        subscriber_ok = bool(read.ok and read.msisdn_matches)
    if read.ok and not subscriber_ok and "NUMBER_MISMATCH" not in problems:
        problems.append("SUBSCRIBER_MISMATCH")
    status = (read.supplier_status or "").strip().lower()
    if read.ok and purpose == P.BAR:
        if status in barred_statuses():
            pass
        elif status in suspended_statuses():
            proven = incident.line_status_at_report == "active" and incident.status_before_bar == LS.ACTIVE
            if not proven and not allow_unproven_suspension:
                problems.append("SUSPENSION_NOT_PROVEN_OURS")
        else:
            problems.append("NOT_BARRED")
    elif read.ok and purpose == P.RESTORE and not read.active:
        problems.append("NOT_ACTIVE")
    return problems, sim_ok, subscriber_ok, basis


def _record_read(incident, read, purpose, actor, problems, sim_ok, subscriber_ok, basis) -> IncidentSupplierRead:
    evidence = IncidentSupplierRead.objects.create(
        tenant=incident.tenant, incident=incident, purpose=purpose, read_ok=read.ok,
        supplier_status=(read.supplier_status or "")[:32], correlation_id=(read.correlation_id or "")[:128],
        read_at=read.read_at, sim_matches=sim_ok, msisdn_matches=bool(read.msisdn_matches),
        subscriber_matches=subscriber_ok, subscriber_basis=basis, response_sha256=read.response_sha256 or "",
        accepted=not problems, problems=problems, recorded_by=actor if getattr(actor, "pk", None) else None,
    )
    incident.supplier_status = evidence.supplier_status
    incident.supplier_correlation_id = evidence.correlation_id
    incident.supplier_read_at = read.read_at or timezone.now()
    return evidence


def _is_stale(incident, read) -> bool:
    """An older read than the last one we used never overrides it."""
    return bool(incident.supplier_read_at and read.read_at and read.read_at < incident.supplier_read_at)


def _read_detail(evidence) -> dict:
    return {"evidence": evidence.reference, "supplier_status": evidence.supplier_status,
            "correlation_id": evidence.correlation_id, "problems": evidence.problems}


# ── Report (bar authorised by the report itself) ─────────────────────────


def _session_review(line, reporter, request) -> list:
    """Unusual-session signals for a self-service report (G6). Never blocks."""
    from . import replacement

    reasons = []
    changes = recent_changes(reporter, 1)
    if changes.kinds & {AccountSecurityEvent.Kind.PASSWORD_CHANGED, AccountSecurityEvent.Kind.EMAIL_CHANGED}:
        reasons.append("RECENT_PASSWORD_OR_EMAIL_CHANGE")
    if replacement._under_review(reporter, []):
        reasons.append("ACCOUNT_UNDER_REVIEW")
    since = timezone.now() - timedelta(hours=24)
    if LineSecurityIncident.objects.filter(reported_by=reporter, reported_at__gte=since).exists():
        reasons.append("REPEAT_REPORTS")
    ip = _risk_signals(request).get("ip")
    if ip and LineSecurityIncident.objects.filter(reported_at__gte=since, risk_signals__ip=ip).exclude(
            owner_id=line.owner_id).exists():
        reasons.append("SAME_DEVICE_OTHER_ACCOUNTS")
    created = getattr(getattr(request, "auth", None), "created", None)
    if created is not None and timezone.now() - created <= new_session_window():
        reasons.append("NEW_SESSION")
    return reasons


def _alert_security(incident, reasons):
    from core.notify import notify_security_of_unusual_session

    ref, line_ref = incident.reference, str(incident.line.uuid)
    lines = [SESSION_REVIEW[r] for r in reasons]
    transaction.on_commit(lambda: notify_security_of_unusual_session(ref, line_ref, lines))


def report(line, *, reported_by, reason: str, channel: str, request=None, note: str = "") -> tuple:
    """Open an incident. Returns (incident, created).

    Assisted: `reported_by` is a staff member with `report_security_incident`.
    Self-service (only when switched on): `reported_by` must own the line.
    A second report on a line that already has an open incident returns that
    incident (created=False). No supplier command is created here (G9).
    """
    if reason not in LineSecurityIncident.Reason.values:
        raise IncidentError("INVALID_REASON", "Tell us whether the SIM was lost, stolen or used without permission.", 422)
    if channel == LineSecurityIncident.Channel.SELF_SERVICE:
        if not self_report_enabled():
            from .presenter import INCIDENT_COPY

            raise IncidentError("ASSISTED_ONLY", INCIDENT_COPY["assisted_only"], 403)
        if reported_by is None or not reported_by.is_authenticated or line.owner_id != reported_by.pk:
            raise IncidentError("LINE_NOT_FOUND", "We couldn't find that line on your account.", 404)
        since = timezone.now() - timedelta(hours=24)
        if LineSecurityIncident.objects.filter(reported_by=reported_by, reported_at__gte=since).count() \
                >= daily_report_limit():
            from core.contact import phone

            raise IncidentError(
                "REPORT_LIMIT_REACHED",
                f"You've reported several SIMs today. Please contact us on {phone()} so we can help.", 429,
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
            signals = _risk_signals(request)
            review = []
            if channel == LineSecurityIncident.Channel.SELF_SERVICE:
                # Before the incident exists and before cases are pre-empted to HOLD_FRAUD.
                review = _session_review(line, reported_by, request)
                if review:
                    signals["session_review"] = review
            incident = LineSecurityIncident.objects.create(
                line=line, owner=line.owner, reported_by=reported_by, report_channel=channel, reason=reason,
                reported_sim=line.sim, risk_signals=signals, line_status_at_report=line.status or "",
            )
            _event(incident, "reported", actor=reported_by, before="", reason=note,
                   detail={"channel": channel, "reason": reason})
            # The report authorises the bar; the work item comes when Ops carry it out.
            _event(incident, "bar_authorised", actor=reported_by, detail={"channel": channel})
            if review:
                _event(incident, "session_review_flagged", actor=reported_by, detail={"signals": review})
                _alert_security(incident, review)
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
    """Close a report before any bar was ever carried out (staff only, e.g. SIM found at once)."""
    _require(actor, "report")
    if not reason.strip():
        raise IncidentError("REASON_REQUIRED", "Say why the report is withdrawn.", 422)
    with transaction.atomic():
        incident = _lock(incident)
        if incident.status != I.REPORTED or incident.commands.filter(operation=OP.SECURITY_BAR).exists():
            raise IncidentError("BAR_ALREADY_SENT", "The bar was already carried out; it can only be lifted by a restore.")
        return _move(incident, I.CLOSED, actor=actor, kind="withdrawn", reason=reason)


# ── Bar ──────────────────────────────────────────────────────────────────


def record_bar_execution(incident, *, executor, ticket_reference: str, status_before_bar: str,
                         correlation_id: str = "") -> LineSecurityIncident:
    """Network Ops: the bar was carried out in Auriga. Always allowed (protective).

    Creates the bar work item (G9). `status_before_bar` is what the line
    showed in Auriga just before the bar: active, suspended or unknown.
    """
    _require(executor, "execute_bar")
    if not ticket_reference.strip():
        raise IncidentError("TICKET_REQUIRED", "Enter the Auriga / Ops ticket reference.", 422)
    if status_before_bar not in LS.values:
        raise IncidentError("STATUS_BEFORE_BAR_REQUIRED", "Say what Auriga showed for the line before the bar.", 422)
    with transaction.atomic():
        incident = _lock(incident)
        if incident.status != I.REPORTED or _open_command(incident, OP.SECURITY_BAR) is not None:
            raise IncidentError("NO_BAR_PENDING", "There is no bar waiting to be carried out on this incident.")
        command = _new_command(incident, OP.SECURITY_BAR, authorised_by=_bar_authoriser(incident))
        command.status = C.SENT
        command.executed_by = executor
        command.executed_at = timezone.now()
        command.ticket_reference = ticket_reference.strip()[:64]
        command.correlation_id = correlation_id.strip()[:128]
        command.save()
        incident.status_before_bar = status_before_bar
        return _move(incident, I.BAR_PENDING, actor=executor, kind="bar_executed",
                     detail={"command": str(command.uuid), "ticket": command.ticket_reference,
                             "status_before_bar": status_before_bar})


def _bar_command(incident):
    return incident.commands.filter(operation=OP.SECURITY_BAR).order_by("-created_at", "-id").first()


def confirm_bar(incident, *, actor=None, read=None) -> LineSecurityIncident:
    """Fresh supplier read after the bar. BARRED only if the read proves it."""
    read = read or supplier.read_line(incident.line)
    with transaction.atomic():
        incident = _lock(incident)
        if incident.status not in (I.BAR_PENDING, I.BAR_UNCONFIRMED):
            raise IncidentError("NO_BAR_TO_CONFIRM", "This incident has no bar waiting for confirmation.")
        if _is_stale(incident, read):
            _event(incident, "stale_read_ignored", actor=actor, detail={"correlation_id": read.correlation_id})
            return incident
        command = _open_command(incident, OP.SECURITY_BAR)
        last = _bar_command(incident)
        not_before = last.executed_at if last is not None else incident.bar_sent_at
        problems, sim_ok, sub_ok, basis = _judge(incident, read, P.BAR, not_before=not_before)
        evidence = _record_read(incident, read, P.BAR, actor, problems, sim_ok, sub_ok, basis)
        if not problems:
            if command is not None:
                command.status = C.ACKNOWLEDGED
                command.acknowledged_at = timezone.now()
                command.save(update_fields=["status", "acknowledged_at", "updated_at"])
            incident.bar_evidence = evidence
            return _move(incident, I.BARRED, actor=actor, kind="bar_confirmed", detail=_read_detail(evidence))
        if command is not None and command.status == C.SENT:
            command.status = C.UNKNOWN
            command.last_error = {"problems": problems, "supplier_status": evidence.supplier_status}
            command.save(update_fields=["status", "last_error", "updated_at"])
        if incident.status == I.BAR_UNCONFIRMED:
            incident.save()
            _event(incident, "bar_still_unconfirmed", actor=actor, detail=_read_detail(evidence))
            return incident
        _alert(incident, "Emergency bar NOT confirmed by the network",
               f"Supplier read ok: {read.ok}; status: {incident.supplier_status or 'unknown'}.",
               *[PROBLEMS[p] for p in problems],
               "Check the line in Auriga. Do not send the bar again until you know whether it was applied.")
        return _move(incident, I.BAR_UNCONFIRMED, actor=actor, kind="bar_unconfirmed", detail=_read_detail(evidence))


def confirm_bar_with_evidence(incident, *, actor, evidence_reference: str, reason: str,
                              read=None) -> LineSecurityIncident:
    """A second person confirms a bar the automatic check couldn't prove
    because the line was already suspended (or not shown active) before it.

    Needs: execute_bar, someone other than whoever recorded the bar, the
    Auriga evidence reference and a reason, and a fresh read of the same SIM
    and subscriber still showing a bar or suspension. Every other check
    stays. Returns the incident unchanged (with the read recorded) if the
    read doesn't support it.
    """
    _require(actor, "execute_bar")
    if not (evidence_reference.strip() and reason.strip()):
        raise IncidentError("EVIDENCE_REQUIRED", "Enter the Auriga evidence reference and a reason.", 422)
    read = read or supplier.read_line(incident.line)
    with transaction.atomic():
        incident = _lock(incident)
        if incident.status != I.BAR_UNCONFIRMED:
            raise IncidentError("NO_BAR_TO_CONFIRM", "Only an unconfirmed bar can be confirmed this way.")
        last = _bar_command(incident)
        if last is None or last.status not in (C.SENT, C.UNKNOWN):
            raise IncidentError("NO_BAR_SENT", "There is no carried-out bar to confirm.")
        if last.executed_by_id == actor.pk:
            raise IncidentError("SAME_PERSON", "The person who recorded the bar can't also confirm it this way.", 403)
        if _is_stale(incident, read):
            _event(incident, "stale_read_ignored", actor=actor, detail={"correlation_id": read.correlation_id})
            return incident
        problems, sim_ok, sub_ok, basis = _judge(incident, read, P.BAR, not_before=last.executed_at,
                                                 allow_unproven_suspension=True)
        evidence = _record_read(incident, read, P.BAR, actor, problems, sim_ok, sub_ok, basis)
        if problems:
            incident.save()
            _event(incident, "bar_still_unconfirmed", actor=actor, reason=reason, detail=_read_detail(evidence))
            return incident
        last.status = C.ACKNOWLEDGED
        last.acknowledged_at = timezone.now()
        last.save(update_fields=["status", "acknowledged_at", "updated_at"])
        incident.bar_evidence = evidence
        detail = _read_detail(evidence)
        detail["auriga_evidence"] = evidence_reference.strip()[:128]
        return _move(incident, I.BARRED, actor=actor, kind="bar_confirmed_with_evidence", reason=reason, detail=detail)


def record_bar_refusal(incident, *, executor, reason: str) -> LineSecurityIncident:
    """Network Ops: the network refused the bar. BAR_UNCONFIRMED (Handoff §03)."""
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
            command.last_error = {"refused": reason[:255]}
            command.save(update_fields=["status", "last_error", "updated_at"])
        _alert(incident, "Emergency bar REFUSED by the network", f"Reason: {reason}",
               "The line is not protected. Reconcile it in Auriga (take a supplier read), then retry the bar.")
        if incident.status == I.BAR_UNCONFIRMED:
            incident.save()
            _event(incident, "bar_refused", actor=executor, reason=reason)
            return incident
        return _move(incident, I.BAR_UNCONFIRMED, actor=executor, kind="bar_refused", reason=reason)


def retry_bar(incident, *, actor, reason: str) -> LineSecurityIncident:
    """Authorise a new bar after it was refused or not confirmed. Needs a
    reason and a supplier read taken since the last bar (reconcile first);
    never automatic. Ops then record the new bar as usual."""
    _require(actor, "report")
    if not reason.strip():
        raise IncidentError("REASON_REQUIRED", "Say why the bar is being sent again.", 422)
    with transaction.atomic():
        incident = _lock(incident)
        if incident.status != I.BAR_UNCONFIRMED:
            raise IncidentError("RETRY_NOT_ALLOWED", "A bar can only be retried after it was refused or not confirmed.")
        last = _bar_command(incident)
        since = last.executed_at if last is not None and last.executed_at else incident.bar_sent_at
        reconciled = incident.reads.filter(purpose=P.BAR, read_ok=True)
        if since is not None:
            reconciled = reconciled.filter(read_at__gte=since)
        if not reconciled.exists():
            raise IncidentError("RECONCILE_FIRST", "Take a supplier read first (\"Confirm bar\") so we know whether "
                                                   "the last bar was applied, then retry.")
        incident.commands.filter(operation=OP.SECURITY_BAR, status__in=IncidentCommand.OPEN_STATUSES).update(
            status=C.FAILED, last_error={"reason": "superseded by retry"}, updated_at=timezone.now())
        _alert(incident, "Emergency bar to carry out again", f"Reason: {reason}")
        return _move(incident, I.REPORTED, actor=actor, kind="bar_retried", reason=reason)


# ── Replacement hook ─────────────────────────────────────────────────────


def _new_sim_state(evidence) -> str:
    if evidence is None:
        return NS.UNKNOWN
    state = (evidence.checks or {}).get("new_sim_state")
    if state in NS.values:
        return state
    # Older or manual evidence without the state: fall back to its Active flag.
    return NS.ACTIVE if evidence.service_active else NS.UNKNOWN


def _record_swap_read(incident, evidence, state) -> IncidentSupplierRead:
    """Keep the swap read as incident evidence (accepted only if still barred)."""
    problems = [] if state == NS.BARRED else [
        "NEW_SIM_ACTIVE" if state == NS.ACTIVE else "NEW_SIM_STATE_UNKNOWN"]
    checks = (evidence.checks or {}) if evidence is not None else {}
    return IncidentSupplierRead.objects.create(
        tenant=incident.tenant, incident=incident, purpose=P.SWAP, read_ok=evidence is not None,
        supplier_status=(evidence.supplier_status if evidence else "")[:32],
        read_at=evidence.fetched_at if evidence else None,
        sim_matches=bool(evidence and evidence.current_serial_is_target),
        msisdn_matches=bool(evidence and evidence.msisdn_matches),
        subscriber_matches=bool(evidence and evidence.subscriber_matches),
        subscriber_basis="subscriber_id" if checks.get("subscriber_basis") == "subscriber_id" else "msisdn",
        response_sha256=(evidence.response_sha256 if evidence else "") or "",
        accepted=not problems, problems=problems,
    )


def on_replacement_bound(case, evidence=None) -> None:
    """A replacement SIM is confirmed bound on a barred line: record SWAPPED.

    Never lifts the bar: service on the new SIM still needs the restore steps.
    The new SIM's state at swap time is kept as evidence (G10). Barred is
    expected; active (the bar didn't carry over, or was lifted for the swap)
    or unknown alerts Security and Network Ops at once. The incident stays
    frozen either way. Called inside the transition's transaction.
    """
    incident = LineSecurityIncident.objects.select_for_update().filter(
        line=case.line, status=I.BARRED).first()
    if incident is None:
        return
    if incident.replacement_case_id is None:
        incident.replacement_case = case
    state = _new_sim_state(evidence)
    read = _record_swap_read(incident, evidence, state)
    incident.new_sim_state_after_swap = state
    incident.swap_evidence = read
    _move(incident, I.SWAPPED, kind="replacement_bound",
          detail={"sim_case": str(case.uuid), "new_sim_state": state, "evidence": read.reference,
                  "supplier_status": read.supplier_status})
    if state != NS.BARRED:
        _alert_new_sim_state(incident, state, read)


def _alert_new_sim_state(incident, state, read):
    from core.notify import notify_security_of_new_sim_state

    ref, line_ref, read_ref, status = incident.reference, str(incident.line.uuid), read.reference, read.supplier_status
    logger.critical("Incident %s: replacement SIM is %s after the swap (supplier status %r, read %s)",
                    ref, state, status, read_ref)
    transaction.on_commit(lambda: notify_security_of_new_sim_state(ref, line_ref, state, status, read_ref))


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
    """Fresh supplier read after the restore. RESTORED (freeze lifted) only if
    the right SIM and subscriber show active."""
    read = read or supplier.read_line(incident.line)
    with transaction.atomic():
        incident = _lock(incident)
        command = _open_command(incident, OP.SECURITY_RESTORE)
        if incident.status != I.RESTORE_PENDING or command is None or command.status not in (C.SENT, C.UNKNOWN):
            raise IncidentError("NO_RESTORE_TO_CONFIRM", "There is no executed restore to confirm.")
        if _is_stale(incident, read):
            _event(incident, "stale_read_ignored", actor=actor, detail={"correlation_id": read.correlation_id})
            return incident
        problems, sim_ok, sub_ok, basis = _judge(incident, read, P.RESTORE, not_before=command.executed_at)
        evidence = _record_read(incident, read, P.RESTORE, actor, problems, sim_ok, sub_ok, basis)
        if not problems:
            command.status = C.ACKNOWLEDGED
            command.acknowledged_at = timezone.now()
            command.save(update_fields=["status", "acknowledged_at", "updated_at"])
            incident.restore_evidence = evidence
            return _move(incident, I.RESTORED, actor=actor, kind="restore_confirmed", detail=_read_detail(evidence))
        first_time = command.status == C.SENT
        command.status = C.UNKNOWN
        command.last_error = {"problems": problems, "supplier_status": evidence.supplier_status}
        command.save(update_fields=["status", "last_error", "updated_at"])
        incident.save()
        _event(incident, "restore_unconfirmed", actor=actor, detail=_read_detail(evidence))
        if first_time:
            _alert(incident, "Restore NOT confirmed by the network",
                   f"Supplier read ok: {read.ok}; status: {incident.supplier_status or 'unknown'}.",
                   *[PROBLEMS[p] for p in problems],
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


def _number_variants(msisdn: str) -> set:
    """+447…, 447…, 07… and 7… all name the same UK number."""
    digits = "".join(ch for ch in str(msisdn or "") if ch.isdigit())
    if digits.startswith("00"):  # 0044… international dialling prefix
        digits = digits[2:]
    if not digits:
        return set()
    if digits.startswith("44"):
        national = digits[2:]
    elif digits.startswith("0"):
        national = digits[1:]
    else:
        national = digits
    return {national, f"0{national}", f"44{national}", f"+44{national}", digits, f"+{digits}"}


def reactivation_blockers(*, sim_serial: str = "", msisdn: str = "") -> list:
    """Why nothing may switch this SIM / number back on (G8: F2 recharge,
    F3 staff reactivation). Empty means allowed.

    Looks the SIM up by serial / ICCID and by number:
    * SIM_RETIRED: the SIM was replaced; it must never come back.
    * LINE_SECURITY_HOLD: an open lost / stolen incident on the line that
      holds the SIM or the number, or on which this SIM was reported.

    A SIM or number we hold no line for (legacy) can't carry an incident, so
    it is allowed.
    """
    from django.db.models import Q

    from apps.add_line.models import Line

    serial = str(sim_serial or "").strip()
    numbers = _number_variants(msisdn)

    sim_q = Q(pk__in=[])
    if serial:
        sim_q |= Q(serial_number=serial) | Q(iccid=serial)
    if numbers:
        sim_q |= Q(msisdn__in=numbers)
    sim_ids = list(Sim.objects.filter(sim_q).values_list("pk", flat=True))

    blockers = []
    if serial and Sim.objects.filter(Q(serial_number=serial) | Q(iccid=serial),
                                     inventory=Sim.Inventory.RETIRED).exists():
        blockers.append("SIM_RETIRED")

    line_q = Q(sim_id__in=sim_ids)
    if numbers:
        line_q |= Q(current_msisdn__in=numbers)
    line_ids = Line.objects.filter(line_q).values_list("pk", flat=True)
    held = LineSecurityIncident.objects.filter(
        Q(line_id__in=line_ids) | Q(reported_sim_id__in=sim_ids),
        status__in=LineSecurityIncident.FREEZING_STATUSES,
    ).exists()
    if held:
        blockers.append("LINE_SECURITY_HOLD")
    return blockers
