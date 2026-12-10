"""Can this line get a replacement SIM, and opening the case (CT-004).

A replacement keeps the SIM type and number (CTO Decision v1.1 Q7): it is a
`SimTypeChangeCase` with `case_kind=REPLACEMENT` and runs the same lifecycle,
verification, stock, maker-checker swap, shared receipt check and supplier
read-back as a type change. This module holds what differs.

Who can open one (v1.1 Q3 / Q14 / Q16, V1.2 §6):
* damaged physical SIM, deleted eSIM: the signed-in owner, when
  `SIM_REPLACEMENT_MODE="on"`; or an agent;
* lost / stolen: an agent only, and only once the line's emergency bar is
  network-confirmed (incident BARRED). The swap goes ahead without unbarring;
* other reasons and legacy-claimed lines: an agent only (supervised).
Customer-made requests are always verified by an agent before anything
happens, exactly like CT-005.

Blocks (Q14): pending activation; suspended for any reason other than our
own security bar (needs review); terminated / cancelled; another open case,
change or transfer on the line; a failed or mismatched supplier read.
On a lost / stolen line, a type change already pre-empted to HOLD_FRAUD by
the report (not sent to the network) is cancelled by the agent's new case,
so it no longer holds the line.

Risk (Q13): account changes in the last 14 days, a legacy-claimed line,
repeated requests, lost / stolen, or an agent-opened case on an account
under review all raise the tier to high (second approver for verification).
No IMEI checks (Q10). No charge in Phase 1 (Q5).
"""

from dataclasses import dataclass, field

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from apps.add_line.models import Line
from apps.security.models import SuspiciousReport
from core.contact import phone as support_phone

from ..models import (
    CaseKind, Direction, LineSecurityIncident, ProviderCommand, ReplacementReason, SimTypeChangeCase,
    StatusSource, current_tenant,
)
from . import address, eligibility, incidents, line_lock, quote, stock, supplier
from .transitions import TransitionError, open_case, transition

S = SimTypeChangeCase.Status
R = ReplacementReason

ASSISTED_ONLY_REASONS = {R.LOST, R.STOLEN, R.OTHER}
REASON_SIM_TYPE = {R.DAMAGED: "psim", R.DELETED_ESIM: "esim"}

MESSAGES = {
    "FEATURE_DISABLED": f"Replacement SIMs can't be requested online right now. Please contact us on {support_phone()}.",
    "ASSISTED_ONLY": f"Please contact us on {support_phone()} and our team will arrange your replacement SIM.",
    "INVALID_REASON": "Choose why the SIM needs replacing.",
    "REASON_NOT_FOR_SIM_TYPE": "That reason doesn't match the SIM on this number.",
    "NO_SIM_ON_LINE": "We can't find a SIM on this number.",
    "LINE_PENDING_ACTIVATION": "This number isn't active yet, so its SIM can't be replaced. Please contact support.",
    "LINE_SUSPENDED_REVIEW": f"This number is suspended. Please contact us on {support_phone()} so we can review it.",
    "LINE_NOT_ACTIVE": "This number isn't active, so its SIM can't be replaced.",
    "INCIDENT_REQUIRED": "Report the SIM as lost or stolen first, so we can bar it.",
    "BAR_NOT_CONFIRMED": "We're still confirming the bar on this SIM with the network. A replacement can follow once it's confirmed.",
    "OPEN_REQUEST": "A replacement SIM is already in progress for this number.",
    "LINE_OPERATION_IN_PROGRESS": f"Another change is already in progress on this number. {line_lock.SUPPORT_ROUTE}",
    "PORT_IN_PROGRESS": line_lock.PORT_IN_PROGRESS_MESSAGE,
    "ACCOUNT_UNDER_REVIEW": "We've paused changes to protect your account. Please contact our security support team.",
    "SUPPLIER_STATUS_UNAVAILABLE": "We can't check your SIM with our network partner right now. Please try again later or contact support.",
    "SUPPLIER_NOT_ACTIVE": "Our network partner doesn't show this SIM as active. Please contact support.",
    "SUPPLIER_NOT_BARRED": "The network doesn't show this SIM as barred any more. Please contact support.",
    "SUPPLIER_MISMATCH": "We need to check this number's details before its SIM can be replaced. Please contact support.",
}

BLOCK_STATUS = {"SUPPLIER_STATUS_UNAVAILABLE": 503, "FEATURE_DISABLED": 403, "ASSISTED_ONLY": 403,
                "INVALID_REASON": 422, "REASON_NOT_FOR_SIM_TYPE": 422}


def mode() -> str:
    """off | assisted_only (agents only, default) | on (customers may request too)."""
    return getattr(settings, "SIM_REPLACEMENT_MODE", "assisted_only")


@dataclass
class ReplacementAssessment:
    line: Line
    reason: str
    case_kind: str = CaseKind.REPLACEMENT
    current_type: str = ""
    target_type: str = ""
    direction: str = ""
    blocked: list = field(default_factory=list)
    risk_flags: list = field(default_factory=list)
    history_status: str = ""
    requires_assistance: bool = False
    read: supplier.LineRead | None = None
    incident: LineSecurityIncident | None = None
    open_case: SimTypeChangeCase | None = None
    # A type change pre-empted by this line's lost / stolen report, which the
    # agent's replacement will cancel.
    superseded_case: SimTypeChangeCase | None = None
    stock_available: bool | None = None

    @property
    def eligible(self) -> bool:
        return not self.blocked

    @property
    def risk_tier(self) -> str:
        return "high" if eligibility.HIGH_RISK_FLAGS & set(self.risk_flags) else "standard"

    @property
    def lost_or_stolen(self) -> bool:
        return self.reason in (R.LOST, R.STOLEN)

    @property
    def supplier_unavailable(self) -> bool:
        return "SUPPLIER_STATUS_UNAVAILABLE" in self.blocked


def reasons_for(line) -> list:
    """The reasons that fit the SIM on this line (deleted eSIM only for eSIM, damaged only for a card)."""
    sim_type = line.sim.sim_type_key if line.sim_id else ""
    return [r for r in R.values if REASON_SIM_TYPE.get(r, sim_type) == sim_type]


def first_block(result: ReplacementAssessment) -> tuple[str, str]:
    code = result.blocked[0]
    return code, MESSAGES.get(code, "A replacement SIM isn't available.")


def raise_if_blocked(result: ReplacementAssessment):
    if result.eligible:
        return
    code, message = first_block(result)
    error = TransitionError(code, message, BLOCK_STATUS.get(code, 409))
    error.correlation_id = result.read.correlation_id if result.read else ""
    raise error


def _preempted_by(incident, case) -> bool:
    """True if `case` is a type change this incident put on hold before it reached the network."""
    if incident is None or case.is_replacement or case.status != S.HOLD_FRAUD or case.supplier_submitted:
        return False
    if case.commands.filter(status__in=(ProviderCommand.Status.SENT, ProviderCommand.Status.UNKNOWN)).exists():
        return False
    return incident.events.filter(kind="preempt_held", detail__sim_case=str(case.uuid)).exists()


def _under_review(user, ignore_case_ids) -> bool:
    held = SimTypeChangeCase.objects.filter(owner=user, status=S.HOLD_FRAUD).exclude(pk__in=ignore_case_ids)
    if held.exists():
        return True
    since = timezone.now() - eligibility.REVIEW_WINDOW
    return SuspiciousReport.objects.filter(user=user, created_at__gte=since).exists()


def assess(user, line, *, reason: str, assisted: bool = False, read_supplier: bool = True,
           this_case: SimTypeChangeCase | None = None, supplier_read=None) -> ReplacementAssessment:
    """Eligibility and risk for replacing `line`'s SIM.

    `assisted`: an agent is opening the case (lost / stolen / other allowed).
    `this_case`: re-checking an existing case (after verification); it doesn't block itself.
    `supplier_read`: reuse a read just taken (the options view assesses every reason at once).
    """
    result = ReplacementAssessment(line=line, reason=reason)
    if mode() == "off":
        result.blocked.append("FEATURE_DISABLED")
        return result
    if reason not in R.values:
        result.blocked.append("INVALID_REASON")
        return result
    if line.sim_id is None:
        result.blocked.append("NO_SIM_ON_LINE")
        return result

    result.current_type = result.target_type = line.sim.sim_type_key
    result.direction = Direction.for_replacement(result.current_type)
    if REASON_SIM_TYPE.get(reason, result.current_type) != result.current_type:
        result.blocked.append("REASON_NOT_FOR_SIM_TYPE")

    legacy = line.source == Line.Source.LEGACY_CLAIM
    result.requires_assistance = reason in ASSISTED_ONLY_REASONS or legacy
    if not assisted and (result.requires_assistance or mode() != "on"):
        result.blocked.append("ASSISTED_ONLY")

    # Security incident on the line.
    result.incident = incidents.open_incident(line)
    barred = result.incident is not None and result.incident.status in (
        LineSecurityIncident.Status.BARRED, LineSecurityIncident.Status.SWAPPED)
    if result.lost_or_stolen:
        if result.incident is None:
            result.blocked.append("INCIDENT_REQUIRED")
        elif not barred:
            result.blocked.append("BAR_NOT_CONFIRMED")
    elif result.incident is not None:
        # The line is frozen: only a lost / stolen replacement may run on it.
        result.blocked.append("LINE_OPERATION_IN_PROGRESS")

    # Line status (Q14).
    if line.status == Line.Status.PENDING_ACTIVATION:
        result.blocked.append("LINE_PENDING_ACTIVATION")
    elif line.status == Line.Status.SUSPENDED and not barred:
        result.blocked.append("LINE_SUSPENDED_REVIEW")
    elif line.status not in (Line.Status.ACTIVE, Line.Status.SUSPENDED):
        result.blocked.append("LINE_NOT_ACTIVE")

    # Anything else running on the line.
    open_cases = SimTypeChangeCase.objects.filter(line=line).exclude(
        status__in=SimTypeChangeCase.TERMINAL_STATUSES)
    if this_case is not None:
        open_cases = open_cases.exclude(pk=this_case.pk)
    for case in open_cases:
        if assisted and result.lost_or_stolen and _preempted_by(result.incident, case):
            result.superseded_case = case
            continue
        result.open_case = case
        result.blocked.append("OPEN_REQUEST" if case.is_replacement else "LINE_OPERATION_IN_PROGRESS")
        break
    if result.open_case is None:
        held = line_lock.current_lock(line)
        own = {str(c.uuid) for c in (this_case, result.superseded_case) if c is not None}
        if held is not None and held.reference not in own:
            result.blocked.append("LINE_OPERATION_IN_PROGRESS")
        elif line_lock.open_port_request(line) is not None:
            result.blocked.append("PORT_IN_PROGRESS")

    # Account review: a block for the customer, a high-risk flag when an agent is handling it.
    ignore = [c.pk for c in (this_case, result.superseded_case) if c is not None]
    under_review = _under_review(user, ignore)
    if under_review and not assisted:
        result.blocked.append("ACCOUNT_UNDER_REVIEW")

    # Fresh supplier read: the number must agree; the SIM must be active, or
    # barred by us when this is a lost / stolen replacement.
    if read_supplier and not any(b in result.blocked for b in ("LINE_PENDING_ACTIVATION", "LINE_NOT_ACTIVE")):
        result.read = supplier_read or supplier.read_line(line)
        status = (result.read.supplier_status or "").strip().lower()
        if not result.read.ok:
            result.blocked.append("SUPPLIER_STATUS_UNAVAILABLE")
        elif not result.read.msisdn_matches:
            result.blocked.append("SUPPLIER_MISMATCH")
        elif barred and status not in incidents.blocking_statuses():
            result.blocked.append("SUPPLIER_NOT_BARRED")
        elif not barred and not result.read.active:
            result.blocked.append("SUPPLIER_NOT_ACTIVE")

    flags, result.history_status = eligibility.risk_flags(user, line)
    if result.lost_or_stolen:
        flags.append("LOST_STOLEN_REPLACEMENT")
    if under_review and assisted:
        flags.append("ACCOUNT_UNDER_REVIEW")
    result.risk_flags = sorted(set(flags))

    probe = SimTypeChangeCase(tenant=current_tenant(), to_type=result.target_type)
    result.stock_available = stock.available_count(probe) > 0
    return result


def build_quote(user, result: ReplacementAssessment, *, device: dict) -> dict:
    """Signed £0 quote for the customer to accept (same signing as CT-005)."""
    return quote.build_quote(user, result, device=device)


def _open(owner, line, result, *, actor, source, consent, clean_address, accepted_quote=None):
    """Shared tail of both create paths. Runs inside the caller's transaction."""
    if result.superseded_case is not None:
        transition(result.superseded_case, S.CANCELLED, source=StatusSource.SUPPORT, actor=actor,
                   actor_role="security_support",
                   reason=f"superseded by a replacement after the {result.reason} report",
                   detail={"incident": result.incident.reference})
    case = open_case(owner=owner, line=line, to_type=result.target_type, actor=actor, consent=consent,
                     kind=CaseKind.REPLACEMENT, reason=result.reason, source=source)
    case.risk_flags = result.risk_flags
    fields = ["risk_flags", "updated_at"]
    if accepted_quote is not None:
        case.quote, case.quote_hash, case.quote_version = (
            accepted_quote, accepted_quote["quote_hash"], accepted_quote["quote_version"])
        fields += ["quote", "quote_hash", "quote_version"]
    case.save(update_fields=fields)
    if result.lost_or_stolen and result.incident is not None:
        LineSecurityIncident.objects.filter(pk=result.incident.pk, replacement_case__isnull=True) \
            .update(replacement_case=case, updated_at=timezone.now())
        result.incident.events.create(
            tenant=result.incident.tenant, actor=actor, kind="replacement_opened",
            status_before=result.incident.status, status_after=result.incident.status,
            version=result.incident.version, detail={"sim_case": str(case.uuid)},
        )
    case = transition(case, S.ELIGIBILITY_PENDING, source=StatusSource.SYSTEM,
                      detail={"risk_tier": result.risk_tier, "history": result.history_status,
                              "supplier_ref": result.read.correlation_id if result.read else ""})
    if clean_address is not None:
        from .requests import address_source_for

        case = address.set_delivery_address(case, clean_address, source=address_source_for(owner, clean_address),
                                            actor=actor)
    return transition(case, S.VERIFY_REQUIRED, source=StatusSource.SYSTEM)


def create_request(user, line, data: dict, *, meta: dict | None = None) -> SimTypeChangeCase:
    """The signed-in owner asks for a replacement (damaged SIM / deleted eSIM only)."""
    from .requests import check_consent

    if line.owner_id != getattr(user, "pk", None):
        raise TransitionError("LINE_NOT_FOUND", "We couldn't find that line on your account.", 404)
    result = assess(user, line, reason=str(data.get("reason") or ""))
    raise_if_blocked(result)
    if quote.device_problems(result.target_type, data.get("device")):
        raise TransitionError("DEVICE_NOT_READY", "Please confirm your device is ready for the new SIM.", 422)
    accepted = quote.verify_quote(user, result, data.get("quote"))
    check_consent(data.get("consent"))
    clean_address = address.normalise_uk_address(data.get("delivery_address")) if result.target_type == "psim" else None
    meta = meta or {}
    consent = {
        "wording_version": settings.SIM_CHANGE_CONSENT_VERSION, "accepted_at": meta.get("now"),
        "ip_address": meta.get("ip"), "user_agent": (meta.get("user_agent") or "")[:255],
    }
    with transaction.atomic():
        return _open(user, line, result, actor=user, source=StatusSource.CUSTOMER, consent=consent,
                     clean_address=clean_address, accepted_quote=accepted)


def create_assisted(agent, line, data: dict) -> SimTypeChangeCase:
    """An agent opens a replacement for the line's owner (any reason; lost / stolen after a confirmed bar).

    The customer still confirms the quote themselves after verification.
    """
    from .operations import require

    require(agent, "cases")
    note = str(data.get("note") or "").strip()
    if not note:
        raise TransitionError("NOTE_REQUIRED", "Record how the customer contacted us and why.", 422)
    result = assess(line.owner, line, reason=str(data.get("reason") or ""), assisted=True)
    raise_if_blocked(result)
    clean_address = address.normalise_uk_address(data.get("delivery_address")) if result.target_type == "psim" else None
    consent = {
        "assisted": True, "agent": agent.pk, "note": note[:255],
        "wording_version": settings.SIM_CHANGE_CONSENT_VERSION, "accepted_at": timezone.now().isoformat(),
    }
    with transaction.atomic():
        return _open(line.owner, line, result, actor=agent, source=StatusSource.SUPPORT, consent=consent,
                     clean_address=clean_address)
