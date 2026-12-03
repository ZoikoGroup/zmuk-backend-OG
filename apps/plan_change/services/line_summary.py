"""Plan-change fields for each line on GET /api/v1/lines/ (frontend request §2, Screen 1).

Everything comes from verified sources; anything not verified is null:

* price, contract dates and renewal date from the line's VERIFIED ledger record,
  each only when that part is proven with its own evidence (V1.2 5.2) —
  the customer's real payable price, never the catalogue;
* minutes / texts / plan version from the plan's live approved tariff;
* `balance_owed` is always null: no billing system exists yet (C6);
* `managed_by_account_holder` is always false: only the account holder
  manages a line in this release (C7).

`can_change_plan` uses the same checks as the plan-change journey, so the
badge and the journey never disagree. Owned lines are always listed, even
when their commercial data is incomplete; the reason says why (V1.1 §04).
"""

from apps.line_ledger import services as ledger

from . import eligibility
from .gate import DRY_RUN, mode_for, uk_today
from .presenter import CUSTOMER_STATUS
from .transitions import can_cancel

NOT_AVAILABLE = ("not_available", "Changing your plan online isn't available yet.")


def months_remaining(end, today) -> int | None:
    if end is None:
        return None
    if end < today:
        return 0
    months = (end.year - today.year) * 12 + (end.month - today.month)
    return max(0, months - 1 if end.day < today.day else months)


def _pending(line, mode):
    change = eligibility.open_request(line, dry_run=mode == DRY_RUN)
    if change is None:
        return None
    quote = change.quote
    return {
        "reference": change.reference,
        "to_plan": quote.body.get("to", {}).get("plan"),
        "to_term": quote.to_term,
        "start_date": change.effective_date.isoformat(),
        "status": CUSTOMER_STATUS[change.status],
        "can_cancel": can_cancel(change),
        "dry_run": change.dry_run,
    }


def _block(line, mode, record_ok):
    if mode is None:
        return NOT_AVAILABLE
    block = eligibility.line_block(line, mode)
    if block:
        return block
    if eligibility.policy_for(mode) is None:
        return NOT_AVAILABLE
    if not record_ok:
        return "contact_support", ledger.CUSTOMER_MESSAGE
    return None


def summary(line, user) -> dict:
    record = ledger.current(line)
    status = ledger.status(line)
    details = eligibility.plan_details(line.plan) if line.plan_id else {}
    mode = mode_for(user, line)  # pilot scope is per line (V1.2 QA-11)
    block = _block(line, mode, status.available)

    # Only parts proven with their own evidence are shown (V1.2 5.2).
    def proven(part):
        return ledger.is_verified(record, part)

    price = record.recurring_price if proven("price") else None
    start = record.contract_start if proven("contract_dates") else None
    end = record.contract_end if proven("contract_dates") else None
    renewal = record.next_renewal_date if proven("renewal_date") else None
    term = (record.term if proven("term") else "") or line.term
    return {
        "nickname": line.nickname or None,
        "plan": {
            "id": line.plan_id,
            "name": line.plan.name if line.plan_id else None,
            "price": str(price) if price is not None else None,
            "data_allowance": details.get("data_allowance"),
            "minutes": details.get("calls"),
            "texts": details.get("texts"),
            "plan_version": details.get("plan_version"),
        } if line.plan_id else None,
        "contract": {
            "term": term or None,
            "start_date": start.isoformat() if start else None,
            "end_date": end.isoformat() if end else None,
            "months_remaining": months_remaining(end, uk_today()),
        },
        "renewal_date": renewal.isoformat() if renewal else None,
        "balance_owed": None,
        "managed_by_account_holder": False,
        "owner_display_name": None,
        "pending_change": _pending(line, mode) if mode else None,
        "can_change_plan": block is None,
        "change_block_reason": {"code": block[0], "message": block[1]} if block else None,
    }
