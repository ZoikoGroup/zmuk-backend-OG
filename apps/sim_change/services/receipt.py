"""Shared physical-SIM handover check for CT-004 and CT-005.

CT-004 Final Clarification V1.2 §5 (Q1, Q2): one receipt-verification policy
for every physical delivery case of both journeys. Knowing the ICCID is NOT
proof of possession and is no longer asked for. Before a physical swap may
be released, all of these must hold:

A  Stock chain       the reserved Swap SIM (with Network Ops' supplier check
                     reference), the approved delivery address and the
                     recorded dispatch/tracking all belong to THIS case.
B  Delivery check    a named staff member checked the courier's actual
                     tracking record for this case's tracking reference: it
                     shows delivered to the approved destination, with an
                     evidence reference.
C  Customer receipt  the signed-in account owner confirmed the parcel arrived.
D  Risk              no recent delivery-address change, no fraud flag or
                     security report, and the line is still the customer's.

Problems with B or D send the case to HOLD_REVIEW. Only a two-person
`HandoverException` can waive them, and only the problems it lists. A and C
can never be waived: they are simply not done yet.

E (swap release) is enforced by `transitions` (PROVIDER_PENDING guard) and
`commands.authorise_swap`, which both call `evaluate`.
"""

from dataclasses import dataclass, field
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from apps.security.models import AccountSecurityEvent, SuspiciousReport

from ..models import (
    CourierCheck, HandoverException, PhysicalFulfilment, SimTypeChangeCase, SimTypeChangeEvent, StatusSource,
    SwapSimStock,
)
from . import address

S = SimTypeChangeCase.Status
P = PhysicalFulfilment

# Problems that are simply "not done yet" (A, C): never waived, never a review.
STOCK_NOT_LINKED = "STOCK_NOT_LINKED"
ADDRESS_NOT_APPROVED = "ADDRESS_NOT_APPROVED"
DISPATCH_NOT_RECORDED = "DISPATCH_NOT_RECORDED"
CUSTOMER_NOT_CONFIRMED = "CUSTOMER_NOT_CONFIRMED"
# Delivery evidence problems (B): review.
COURIER_CHECK_MISSING = "COURIER_CHECK_MISSING"
TRACKING_MISMATCH = "TRACKING_MISMATCH"
NOT_DELIVERED = "NOT_DELIVERED"
DESTINATION_MISMATCH = "DESTINATION_MISMATCH"
# Risk problems (D): review.
RECENT_ADDRESS_CHANGE = "RECENT_ADDRESS_CHANGE"
FRAUD_FLAG = "FRAUD_FLAG"
OWNERSHIP_UNVERIFIED = "OWNERSHIP_UNVERIFIED"

INCOMPLETE = {STOCK_NOT_LINKED, ADDRESS_NOT_APPROVED, DISPATCH_NOT_RECORDED, CUSTOMER_NOT_CONFIRMED}
WAIVABLE = {COURIER_CHECK_MISSING, TRACKING_MISMATCH, NOT_DELIVERED, DESTINATION_MISMATCH,
            RECENT_ADDRESS_CHANGE, FRAUD_FLAG, OWNERSHIP_UNVERIFIED}

STAFF_TEXT = {
    STOCK_NOT_LINKED: "The reserved Swap SIM isn't linked to this case with a supplier check reference.",
    ADDRESS_NOT_APPROVED: "There's no approved delivery address (missing, or its review isn't cleared).",
    DISPATCH_NOT_RECORDED: "Dispatch, carrier and tracking reference aren't recorded.",
    CUSTOMER_NOT_CONFIRMED: "The signed-in customer hasn't confirmed receipt yet.",
    COURIER_CHECK_MISSING: "Nobody has checked the courier's tracking record yet.",
    TRACKING_MISMATCH: "The tracking reference checked at the courier isn't this case's.",
    NOT_DELIVERED: "The courier record doesn't show the parcel as delivered.",
    DESTINATION_MISMATCH: "The courier's delivery destination doesn't match the approved address.",
    RECENT_ADDRESS_CHANGE: "The account's delivery or billing address changed recently.",
    FRAUD_FLAG: "The account has a fraud hold or a recent security report.",
    OWNERSHIP_UNVERIFIED: "The line is no longer owned by this customer, or ownership is unverified.",
}

RISK_CHANGES = (AccountSecurityEvent.Kind.DELIVERY_ADDRESS_CHANGED, AccountSecurityEvent.Kind.BILLING_ADDRESS_CHANGED)


@dataclass
class Evaluation:
    problems: list = field(default_factory=list)
    waived: list = field(default_factory=list)
    courier_check: CourierCheck | None = None

    @property
    def incomplete(self) -> list:
        return [p for p in self.problems if p in INCOMPLETE]

    @property
    def review_reasons(self) -> list:
        """B/D problems not covered by an approved two-person exception."""
        return [p for p in self.problems if p in WAIVABLE and p not in self.waived]

    @property
    def passed(self) -> bool:
        return not self.incomplete and not self.review_reasons

    def staff_summary(self) -> list:
        return [STAFF_TEXT.get(p, p) for p in self.incomplete + self.review_reasons]


def applies(case: SimTypeChangeCase) -> bool:
    """Every physical-SIM delivery case, CT-004 or CT-005."""
    return case.to_type == "psim"


def _normalise_reference(value: str) -> str:
    return "".join(str(value or "").split()).upper()


def latest_courier_check(case) -> CourierCheck | None:
    return case.courier_checks.order_by("-checked_at", "-id").first()


def active_exception(case) -> HandoverException | None:
    return case.handover_exceptions.filter(approved_at__isnull=False, withdrawn_at__isnull=True) \
        .order_by("-approved_at").first()


def _stock_chain(case) -> list:
    problems = []
    linked = case.new_sim_id is not None and SwapSimStock.objects.filter(
        sim_id=case.new_sim_id, reserved_case=case, status=SwapSimStock.Status.RESERVED,
    ).exclude(supplier_check_reference="").exists()
    if not linked:
        problems.append(STOCK_NOT_LINKED)
    if (not case.delivery_snapshot_encrypted or not case.delivery_address_fingerprint
            or address.REVIEW_FLAG in (case.risk_flags or [])):
        problems.append(ADDRESS_NOT_APPROVED)
    if not (case.carrier and case.tracking_reference and case.dispatched_at and case.dispatched_by_id):
        problems.append(DISPATCH_NOT_RECORDED)
    return problems


def _delivery(case, check) -> list:
    if check is None:
        return [COURIER_CHECK_MISSING]
    problems = []
    if _normalise_reference(check.tracking_reference_checked) != _normalise_reference(case.tracking_reference):
        problems.append(TRACKING_MISMATCH)
    if check.outcome != CourierCheck.Outcome.DELIVERED:
        problems.append(NOT_DELIVERED)
    if not check.destination_matches:
        problems.append(DESTINATION_MISMATCH)
    return problems


def _customer(case) -> list:
    confirmed = (case.physical_fulfilment == P.RECEIPT_CONFIRMED and case.receipt_confirmed_at is not None
                 and case.receipt_confirmed_by_id == case.owner_id)
    return [] if confirmed else [CUSTOMER_NOT_CONFIRMED]


def risk_review_days() -> int:
    return int(getattr(settings, "SIM_CHANGE_HANDOVER_RISK_DAYS", 14))


def _risk(case) -> list:
    problems = []
    since = min(case.created_at, timezone.now() - timedelta(days=risk_review_days()))
    if AccountSecurityEvent.objects.filter(user_id=case.owner_id, kind__in=RISK_CHANGES,
                                           occurred_at__gte=since).exists():
        problems.append(RECENT_ADDRESS_CHANGE)
    under_review = (
        SimTypeChangeCase.objects.filter(owner_id=case.owner_id, status=S.HOLD_FRAUD).exclude(pk=case.pk).exists()
        or SuspiciousReport.objects.filter(user_id=case.owner_id, created_at__gte=since).exists()
        or bool(case.fraud_case_reference)
    )
    if under_review:
        problems.append(FRAUD_FLAG)
    if case.line.owner_id != case.owner_id:
        problems.append(OWNERSHIP_UNVERIFIED)
    return problems


def evaluate(case: SimTypeChangeCase) -> Evaluation:
    """The full A–D check. Read-only."""
    result = Evaluation()
    if not applies(case):
        return result
    result.courier_check = latest_courier_check(case)
    result.problems = _stock_chain(case) + _delivery(case, result.courier_check) + _customer(case) + _risk(case)
    exception = active_exception(case)
    if exception is not None:
        result.waived = [p for p in result.problems if p in WAIVABLE and p in (exception.covered_codes or [])]
    return result


def send_to_review(case, reasons: list, *, source=StatusSource.SYSTEM, actor=None) -> SimTypeChangeCase:
    """Put an open case in HOLD_REVIEW for these reasons (no-op if it's there already)."""
    from .transitions import transition

    case.refresh_from_db()
    if not case.is_open or case.status == S.HOLD_REVIEW:
        return case
    if case.status in (S.HOLD_FRAUD, S.RECONCILIATION_REQUIRED):
        return case  # a stronger hold already applies
    return transition(case, S.HOLD_REVIEW, source=source, actor=actor,
                      reason=("handover review: " + ", ".join(reasons))[:255], detail={"reasons": reasons})


# ── Customer: C ───────────────────────────────────────────────────────────

def confirm_by_customer(user, case: SimTypeChangeCase) -> SimTypeChangeCase:
    """The signed-in owner says the parcel for THIS case arrived.

    Nothing is typed in: the ICCID is not a secret and not proof (V1.2 §5 C).
    Any risk problem (D) sends the case straight to enhanced review.
    """
    from .transitions import TransitionError, set_fulfilment

    if user is None or user.pk != case.owner_id:
        raise TransitionError("NOT_PERMITTED", "Only the account holder can confirm this.", 403)
    if not applies(case) or case.physical_fulfilment not in (P.SHIPPED, P.DELIVERED):
        raise TransitionError("TRANSITION_NOT_ALLOWED", "There's no SIM on its way for this request.", 409)

    with transaction.atomic():
        case = set_fulfilment(case, "physical", P.RECEIPT_CONFIRMED, source=StatusSource.CUSTOMER, actor=user)
        case.receipt_confirmed_at = timezone.now()
        case.receipt_confirmed_by = user
        case.save(update_fields=["receipt_confirmed_at", "receipt_confirmed_by", "updated_at"])

    risks = [p for p in _risk(case) if p not in _waived_codes(case)]
    if risks:
        case = send_to_review(case, risks)
    return case


def _waived_codes(case) -> list:
    exception = active_exception(case)
    return list(exception.covered_codes or []) if exception else []


# ── Staff: B ──────────────────────────────────────────────────────────────

def record_courier_check(case: SimTypeChangeCase, *, actor, tracking_reference_checked: str, outcome: str,
                         destination_matches: bool, evidence_reference: str, note: str = "") -> CourierCheck:
    """A named staff member records what the courier's own tracking record shows."""
    from .transitions import TransitionError, set_fulfilment

    if not applies(case) or not case.is_open:
        raise TransitionError("NOT_PHYSICAL", "Only an open physical-SIM request has a courier check.", 409)
    if case.physical_fulfilment not in (P.SHIPPED, P.DELIVERED, P.RECEIPT_CONFIRMED):
        raise TransitionError("NOT_SHIPPED", "Record the dispatch before checking the courier.", 409)
    if outcome not in CourierCheck.Outcome.values:
        raise TransitionError("INVALID_OUTCOME", "Choose what the courier's record shows.", 422)
    if not tracking_reference_checked.strip() or not evidence_reference.strip():
        raise TransitionError("EVIDENCE_REQUIRED",
                              "Record the tracking reference you checked and an evidence reference.", 422)

    with transaction.atomic():
        check = CourierCheck.objects.create(
            tenant=case.tenant, case=case, checked_by=actor,
            tracking_reference_checked=tracking_reference_checked.strip()[:64], outcome=outcome,
            destination_matches=bool(destination_matches), evidence_reference=evidence_reference.strip()[:128],
            note=note.strip()[:255],
        )
        SimTypeChangeEvent.objects.create(
            tenant=case.tenant, case=case, actor=actor, actor_role="courier_check", kind="courier_check_recorded",
            status_source=StatusSource.SUPPORT, version=case.version,
            detail={"check": check.pk, "outcome": outcome, "destination_matches": bool(destination_matches)},
        )
        problems = _delivery(case, check)
        if not problems and case.physical_fulfilment == P.SHIPPED and case.status != S.HOLD_FRAUD:
            set_fulfilment(case, "physical", P.DELIVERED, source=StatusSource.SUPPORT, actor=actor,
                           actor_role="courier_check", reason="courier record checked: delivered")

    # A mismatch is suspicious at any time. "Not delivered yet" only matters
    # once the customer says they have it.
    case.refresh_from_db()
    suspicious = [p for p in problems if p in (TRACKING_MISMATCH, DESTINATION_MISMATCH)]
    if P.RECEIPT_CONFIRMED == case.physical_fulfilment and NOT_DELIVERED in problems:
        suspicious.append(NOT_DELIVERED)
    suspicious = [p for p in suspicious if p not in _waived_codes(case)]
    if suspicious:
        send_to_review(case, suspicious, source=StatusSource.SUPPORT, actor=actor)
    return check


# ── Staff: two-person exception for D / B ─────────────────────────────────

def request_exception(case: SimTypeChangeCase, *, actor, method: str, reason: str,
                      evidence_reference: str = "") -> HandoverException:
    from .transitions import TransitionError

    if case.status != S.HOLD_REVIEW:
        raise TransitionError("NOT_IN_REVIEW", "Only a request in enhanced review can get an exception.", 409)
    if method not in HandoverException.Method.values:
        raise TransitionError("INVALID_METHOD", "Choose how the exception was established.", 422)
    if not reason.strip():
        raise TransitionError("REASON_REQUIRED", "Document why the exception is justified.", 422)
    covered = evaluate(case).review_reasons
    if not covered:
        raise TransitionError("NOTHING_TO_WAIVE", "There's no delivery or risk problem to make an exception for.", 409)
    if case.handover_exceptions.filter(approved_at__isnull=True, withdrawn_at__isnull=True).exists():
        raise TransitionError("EXCEPTION_PENDING", "An exception is already waiting for approval.", 409)
    with transaction.atomic():
        exception = HandoverException.objects.create(
            tenant=case.tenant, case=case, method=method, reason=reason.strip()[:255],
            evidence_reference=evidence_reference.strip()[:128], covered_codes=covered, requested_by=actor,
        )
        SimTypeChangeEvent.objects.create(
            tenant=case.tenant, case=case, actor=actor, actor_role="security_fraud", kind="handover_exception_requested",
            status_source=StatusSource.SUPPORT, version=case.version, reason=reason.strip()[:255],
            detail={"exception": exception.pk, "method": method, "covers": covered},
        )
    return exception


def approve_exception(exception: HandoverException, *, approver) -> SimTypeChangeCase:
    """Second person approves; the case resumes where it was held from."""
    from .transitions import TransitionError, transition

    with transaction.atomic():
        exception = HandoverException.objects.select_for_update().get(pk=exception.pk)
        if exception.approved_at or exception.withdrawn_at:
            raise TransitionError("EXCEPTION_CLOSED", "This exception has already been decided.", 409)
        if approver.pk == exception.requested_by_id:
            raise TransitionError("SEPARATION_OF_DUTIES", "A second, different person must approve the exception.", 403)
        case = exception.case
        if case.status != S.HOLD_REVIEW:
            raise TransitionError("NOT_IN_REVIEW", "This request is no longer in enhanced review.", 409)
        exception.approved_by = approver
        exception.approved_at = timezone.now()
        exception.save(update_fields=["approved_by", "approved_at"])
        SimTypeChangeEvent.objects.create(
            tenant=case.tenant, case=case, actor=approver, actor_role="security_fraud", kind="handover_exception_approved",
            status_source=StatusSource.SUPPORT, version=case.version,
            detail={"exception": exception.pk, "requested_by": exception.requested_by_id},
        )
        remaining = evaluate(case).review_reasons
        if remaining:
            raise TransitionError("NEW_PROBLEMS", "New problems appeared that this exception doesn't cover: "
                                  + ", ".join(remaining), 409)
        return transition(case, case.held_from_status, source=StatusSource.SUPPORT, actor=approver,
                          actor_role="security_fraud", reason="two-person handover exception approved")


def withdraw_exception(exception: HandoverException, *, actor, reason: str) -> HandoverException:
    from .transitions import TransitionError

    if not reason.strip():
        raise TransitionError("REASON_REQUIRED", "Say why the exception is withdrawn.", 422)
    with transaction.atomic():
        exception = HandoverException.objects.select_for_update().get(pk=exception.pk)
        if exception.withdrawn_at:
            return exception
        exception.withdrawn_at = timezone.now()
        exception.save(update_fields=["withdrawn_at"])
        SimTypeChangeEvent.objects.create(
            tenant=exception.tenant, case=exception.case, actor=actor, actor_role="security_fraud",
            kind="handover_exception_withdrawn", status_source=StatusSource.SUPPORT,
            version=exception.case.version, reason=reason.strip()[:255], detail={"exception": exception.pk},
        )
    return exception
