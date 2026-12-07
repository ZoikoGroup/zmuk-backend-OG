"""Plan-change quote (CTO v1.0 A2–A4, §05; Screen 3 "Confirm impact").

Everything is resolved on the server from the line, the ledger, the policy
rule and the target plan. Rules:

* Start date: the next verified renewal date, or the day after the minimum
  term ends for moves the policy only allows then (A1, A3). Never a
  hard-coded date. No verified date → CONTACT_SUPPORT.
* Same-term upgrade keeps the end date; a new term is a new contract with
  explicit dates (A2).
* Charges are £0.00 only where Finance has signed that none apply to the
  move; otherwise they are null and the quote can't be confirmed online (A4).
* Self-service also needs approved documents and consent wording.
* The quote is stored, scoped to its owner and line, signed, and expires
  after PLAN_CHANGE_QUOTE_MINUTES. Submission re-prices it: any change makes
  the customer quote again (C2).
"""

import calendar
import hashlib
import json
from datetime import date, timedelta
from decimal import Decimal

from django.conf import settings
from django.core import signing
from django.utils import timezone

from apps.add_line.models import Term
from apps.line_ledger import services as ledger

from ..models import PlanChangeQuote, PlanChangeRule as Rule
from . import content, eligibility
from .gate import DRY_RUN, PlanChangeError, mask_msisdn, uk_start_of, uk_today

_SALT = "plan_change.quote"
_MONTHS = {Term.MONTHS_12: 12, Term.MONTHS_24: 24}
ZERO = Decimal("0.00")

BLOCK_MESSAGES = {
    "CHARGES_UNKNOWN": "We can't confirm the charges for this change online. Please contact our support team.",
    "DOCUMENTS_UNAVAILABLE": "The contract documents for this change aren't available online yet. "
                             "Please contact our support team.",
    "CONSENT_UNAVAILABLE": "This change can't be confirmed online yet. Please contact our support team.",
}


def _add_months(d: date, months: int) -> date:
    month = d.month - 1 + months
    year, month = d.year + month // 12, month % 12 + 1
    return date(year, month, min(d.day, calendar.monthrange(year, month)[1]))


def _money(value):
    return None if value is None else str(value)


def _long_date(d: date) -> str:
    return f"{d.day} {d:%b %Y}"


def cutoff_for(effective: date):
    return uk_start_of(effective) - timedelta(hours=settings.PLAN_CHANGE_CANCEL_CUTOFF_HOURS)


def _effective_date(record, rule) -> date | None:
    if rule.timing == Rule.Timing.CONTRACT_END and record.contract_end:
        return record.contract_end + timedelta(days=1)
    return record.next_renewal_date


def _contract(record, rule, effective, to_term):
    if rule.contract_treatment == Rule.ContractTreatment.NEW_CONTRACT:
        return True, effective, _add_months(effective, _MONTHS[to_term]) - timedelta(days=1)
    if rule.contract_treatment == Rule.ContractTreatment.KEEP_END_DATE:
        return False, record.contract_start, record.contract_end
    return False, None, None


def _select(assessment, plan_id):
    """Line-level checks, then the chosen option, as customer errors."""
    if assessment.block:
        raise PlanChangeError("LINE_NOT_ELIGIBLE", assessment.block[1])
    if assessment.policy is None:
        raise PlanChangeError("NOT_AVAILABLE", eligibility.NO_POLICY[1])
    if not assessment.commercial.available:
        raise PlanChangeError("CONTACT_SUPPORT", assessment.commercial.customer_message)
    option = next((o for o in assessment.options if o.plan.pk == plan_id), None)
    if option is None:
        raise PlanChangeError("PLAN_NOT_AVAILABLE", "This plan isn't available.")
    if option.reason_code == eligibility.UNCHANGED[0]:
        raise PlanChangeError("PLAN_UNCHANGED", "This is already your plan.")
    if not option.eligible:
        raise PlanChangeError("PLAN_NOT_AVAILABLE", option.reason)
    return option


def _core(assessment, option) -> tuple[dict, dict]:
    """The customer-facing quote (without id/token/timestamps) and the facts to store."""
    record, rule, line, mode = assessment.commercial.record, option.rule, assessment.line, assessment.mode
    effective = _effective_date(record, rule)
    if effective is None or effective <= uk_today() or cutoff_for(effective) <= timezone.now():
        raise PlanChangeError(
            "CONTACT_SUPPORT",
            "We can't schedule this change online for your next billing date. Please contact our support team.")
    new_contract, to_start, to_end = _contract(record, rule, effective, option.term)

    charges_known = rule.charges_not_applicable is True
    charge = ZERO if charges_known else None
    consent = content.consent(mode)
    if not charges_known:
        block = "CHARGES_UNKNOWN"
    elif not content.documents_available(mode):
        block = "DOCUMENTS_UNAVAILABLE"
    elif consent is None:
        block = "CONSENT_UNAVAILABLE"
    else:
        block = ""

    from_plan = line.plan
    body = {
        "dry_run": mode == DRY_RUN,
        "policy_version": assessment.policy.version,
        "line": {"id": str(line.uuid), "msisdn_masked": mask_msisdn(line.current_msisdn)},
        "from": {
            "plan_id": from_plan.pk if from_plan else None, "plan": from_plan.name if from_plan else None,
            "price": _money(record.recurring_price), "term": record.term,
            "contract_end": record.contract_end.isoformat() if record.contract_end else None,
        },
        "to": {
            "plan_id": option.plan.pk, "plan": option.plan.name, "price": _money(option.price), "term": option.term,
            "contract_start": to_start.isoformat() if to_start else None,
            "contract_end": to_end.isoformat() if to_end else None,
            **eligibility.plan_details(option.plan),
        },
        "start_date": effective.isoformat(),
        "price_difference": _money(option.price_difference),
        "new_contract": new_contract,
        "new_contract_message": assessment.policy.new_contract_message if new_contract else None,
        "charges": {
            "early_exit_charge": _money(charge),
            "early_exit_message": None,  # approved Legal wording not supplied yet
            "part_month_charge": _money(charge),
            "due_today": _money(charge),
            "next_bill_message": f"New price from {_long_date(effective)}",
        },
        "currency": "GBP",
        "vat_basis": "inclusive" if record.prices_include_vat else None,
        "documents": content.documents(mode),
        "consent_version": consent[0] if consent else None,
        "consent_statement": consent[1] if consent else None,
        "cancel_until": cutoff_for(effective).isoformat(),
        "self_service_allowed": not block,
        "blocked_reason": {"code": block, "message": BLOCK_MESSAGES[block]} if block else None,
    }
    facts = dict(
        policy=assessment.policy, ledger_record=record, from_plan=from_plan, from_term=record.term,
        to_plan=option.plan, to_term=option.term, current_amount=record.recurring_price,
        proposed_amount=option.price, effective_date=effective, new_contract=new_contract,
        self_service_allowed=not block, block_code=block, dry_run=mode == DRY_RUN,
    )
    return body, facts


def _hash(body: dict) -> str:
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def token_for(quote: PlanChangeQuote) -> str:
    return signing.dumps({"q": quote.reference, "h": quote.quote_hash}, salt=_SALT)


def build_quote(owner, line, mode: str, plan_id, term: str) -> PlanChangeQuote:
    if term not in Term.values:
        raise PlanChangeError("TERM_INVALID", "Choose 30 days, 12 months or 24 months.", 422)
    try:
        plan_id = int(plan_id)
    except (TypeError, ValueError):
        raise PlanChangeError("PLAN_NOT_AVAILABLE", "This plan isn't available.", 422)
    assessment = eligibility.assess(line, mode, term)
    option = _select(assessment, plan_id)
    body, facts = _core(assessment, option)
    now = timezone.now()
    quote = PlanChangeQuote(owner=owner, line=line, body=body, quote_hash=_hash(body),
                            expires_at=now + timedelta(minutes=settings.PLAN_CHANGE_QUOTE_MINUTES), **facts)
    quote.save()
    return quote


def view(quote: PlanChangeQuote) -> dict:
    return {
        "quote_id": quote.reference,
        "quote_token": token_for(quote),
        "valid_until": quote.expires_at.isoformat(),
        "server_time": timezone.now().isoformat(),
        **quote.body,
    }


def check_still_valid(quote: PlanChangeQuote, token: str, mode: str):
    """Before accepting: token, expiry, single use, mode, and a fresh re-price."""
    try:
        data = signing.loads(token or "", salt=_SALT)
    except signing.BadSignature:
        raise PlanChangeError("QUOTE_INVALID", "This quote isn't valid. Please get a new quote.")
    if data.get("q") != quote.reference or data.get("h") != quote.quote_hash:
        raise PlanChangeError("QUOTE_INVALID", "This quote isn't valid. Please get a new quote.")
    if quote.used_at is not None:
        raise PlanChangeError("QUOTE_USED", "This quote has already been used.")
    if quote.expires_at <= timezone.now():
        raise PlanChangeError("QUOTE_EXPIRED", "Your quote has expired. Please review the change again.")
    if quote.dry_run != (mode == DRY_RUN):
        raise PlanChangeError("QUOTE_INVALID", "This quote isn't valid. Please get a new quote.")
    assessment = eligibility.assess(quote.line, mode, quote.to_term)
    option = _select(assessment, quote.to_plan_id)
    body, _ = _core(assessment, option)
    if _hash(body) != quote.quote_hash:
        raise PlanChangeError("QUOTE_CHANGED", "Something about this change has changed. Please review the new quote.")
