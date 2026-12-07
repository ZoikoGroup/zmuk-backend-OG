"""Customer JSON for plan changes (frontend request §2–§5)."""

from ..models import PlanChangeRequest
from . import eligibility
from .gate import mask_msisdn
from .transitions import BILL, S, SUP, can_cancel

# Our lifecycle → the status values the frontend relies on (plus under_review).
CUSTOMER_STATUS = {
    S.CUSTOMER_ACCEPTED: "requested",
    S.SCHEDULED: "scheduled",
    S.SUPPLIER_PENDING: "processing",
    S.BILLING_PENDING: "processing",
    S.EFFECTIVE: "effective",
    S.CANCELLED: "cancelled",
    S.FAILED: "failed",
    S.MANUAL_REVIEW: "under_review",
    S.BLOCKED: "under_review",
}

MESSAGES = {
    "requested": "We've received your plan change request.",
    "scheduled": "Your plan change is scheduled.",
    "processing": "We're making your plan change with our network partner and checking your bill.",
    "effective": "Your new plan is active.",
    "cancelled": "This plan change was cancelled. Your plan stays as it is.",
    "failed": "We couldn't make this change. Your plan stays as it is.",
    "under_review": "Our team is checking this change. Your plan stays as it is until it's confirmed.",
}

NETWORK = {SUP.NOT_STARTED: "not_started", SUP.WAITING: "waiting", SUP.CONFIRMED: "confirmed", SUP.FAILED: "failed"}
BILLING = {BILL.NOT_STARTED: "not_started", BILL.WAITING: "waiting", BILL.APPROVED: "approved",
           BILL.REJECTED: "rejected"}


def _money(value):
    return None if value is None else str(value)


def eligible_view(assessment) -> dict:
    return {
        "line_id": str(assessment.line.uuid),
        "dry_run": assessment.mode == "dry_run",
        "current_price": _money(assessment.current_price),
        "can_change_plan": assessment.block is None and assessment.policy is not None
        and assessment.commercial.available,
        "change_block_reason": (
            {"code": assessment.block[0], "message": assessment.block[1]} if assessment.block else None),
        "commercial_data": {
            "available": assessment.commercial.available,
            "message": assessment.commercial.customer_message or None,
        },
        "terms_available": assessment.terms_available,
        "plans": [
            {
                "id": o.plan.pk, "name": o.plan.name, **eligibility.plan_details(o.plan),
                "price": _money(o.price), "term": o.term, "price_difference": _money(o.price_difference),
                "eligible": o.eligible,
                "reason": {"code": o.reason_code, "message": o.reason} if not o.eligible else None,
            }
            for o in assessment.options
        ],
        # Never hidden (A1): every unavailable plan carries its own reason above.
        "hidden_reason": None,
        "policy_text": (assessment.policy.policy_text or None) if assessment.policy else None,
    }


def _steps(request: PlanChangeRequest) -> list[dict]:
    terminal_bad = request.status in (S.CANCELLED, S.FAILED)

    def state(done, current=False):
        if done:
            return "done"
        if terminal_bad:
            return "stopped"
        return "current" if current else "pending"

    scheduled = request.status != S.CUSTOMER_ACCEPTED
    return [
        {"key": "requested", "label": "Change requested", "state": "done"},
        {"key": "scheduled", "label": "Scheduled", "state": state(scheduled)},
        {"key": "network", "label": "Network partner processing",
         "state": state(request.supplier_state == SUP.CONFIRMED, request.supplier_state == SUP.WAITING)},
        {"key": "billing", "label": "Billing check",
         "state": state(request.billing_state == BILL.APPROVED, request.billing_state == BILL.WAITING)},
        {"key": "effective", "label": "Effective", "state": state(request.status == S.EFFECTIVE)},
    ]


def request_view(request: PlanChangeRequest) -> dict:
    quote = request.quote
    body = quote.body
    status = CUSTOMER_STATUS[request.status]
    return {
        "reference": request.reference,
        "status": status,
        "internal_status": request.status,
        "message": MESSAGES[status],
        "dry_run": request.dry_run,
        "line": {"id": str(request.line.uuid), "msisdn_masked": mask_msisdn(request.line.current_msisdn)},
        "from_plan": body["from"]["plan"],
        "to_plan": body["to"]["plan"],
        "to_term": quote.to_term,
        "start_date": request.effective_date.isoformat(),
        "new_contract": quote.new_contract,
        "steps": _steps(request),
        "confirmations": {
            "network_partner": NETWORK[request.supplier_state],
            "billing": BILLING[request.billing_state],
        },
        "can_cancel": can_cancel(request),
        "cancel_until": request.cancel_cutoff_at.isoformat(),
        "bill": {
            "this_bill": _money(quote.current_amount),
            "from_date": request.effective_date.isoformat(),
            "new_price": _money(quote.proposed_amount),
            "change_per_month": _money(quote.proposed_amount - quote.current_amount),
        },
        # Confirmation and contract PDFs come with the approved contract pack (Part B).
        "downloads": [],
        "created_at": request.created_at.isoformat(),
    }
