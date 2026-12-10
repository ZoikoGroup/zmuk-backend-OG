"""Which plans a line may move to (CTO v1.0 A1, A5; V1.1 §04).

* Line checks come first: it must be active, have no open plan change and
  not be held by another change or a number transfer.
* Prices come from the plan's own price for that term. No fallback: a plan
  with no price for a term isn't offered on that term.
* The comparison uses the customer's verified payable price from the ledger,
  never the catalogue (A5). Without it, the difference is null and every
  option says to contact support.
* Ineligible plans are listed, disabled, with a specific reason (A1): never
  silently hidden.
"""

from dataclasses import dataclass, field
from decimal import Decimal

from apps.add_line.models import Line, Term
from apps.line_ledger import services as ledger
from apps.plans.models import Plan
from apps.sim_change.services import line_lock
from apps.switch.models import PlanTariff

from ..models import PlanChangePolicy, PlanChangeRequest
from .gate import DRY_RUN

TERM_ORDER = (Term.MONTHS_24, Term.MONTHS_12, Term.DAYS_30)
_PRICE_FIELD = {Term.DAYS_30: "price_30", Term.MONTHS_12: "price_12", Term.MONTHS_24: "price_24"}

_LINE_STATUS_BLOCKS = {
    Line.Status.PENDING_ACTIVATION: ("pending_activation", "This number isn't active yet, so its plan can't be changed."),
    Line.Status.SUSPENDED: ("suspended", "This number is suspended, so its plan can't be changed. Please contact support."),
}
NOT_ACTIVE = ("line_not_active", "This number isn't active, so its plan can't be changed.")
CHANGE_SCHEDULED = ("change_scheduled", "A plan change is already scheduled for this number.")
NO_POLICY = ("not_available", "Changing your plan online isn't available yet.")
UNCHANGED = ("plan_unchanged", "This is your current plan.")
NOT_OFFERED = ("not_offered", "This plan isn't available as a change for your number.")


def term_price(plan: Plan, term: str) -> Decimal | None:
    value = getattr(plan, _PRICE_FIELD[term], None)
    return Decimal(value).quantize(Decimal("0.01")) if value is not None else None


def plan_details(plan: Plan) -> dict:
    """Allowances from the plan's live approved tariff; null when none is approved."""
    tariff = PlanTariff.current(plan.pk)
    return {
        "data_allowance": plan.data_allowance or None,
        "calls": tariff.uk_minutes if tariff else None,
        "texts": tariff.uk_texts if tariff else None,
        "roaming": tariff.roaming_allowance if tariff else None,
        "plan_version": tariff.version if tariff else None,
        "plan_sku": (tariff.plan_sku or None) if tariff else None,
    }


def policy_for(mode: str) -> PlanChangePolicy | None:
    if mode == DRY_RUN:  # internal testing may use an unapproved draft
        return PlanChangePolicy.objects.exclude(state=PlanChangePolicy.State.RETIRED).order_by("-created_at").first()
    return PlanChangePolicy.live().first()


def match_rule(policy, from_plan_id, from_term, to_plan_id, to_term):
    """The most specific rule for this move, or None."""
    best = None
    for rule in policy.rules.all():
        if rule.to_plan_id != to_plan_id or rule.to_term != to_term:
            continue
        if rule.from_plan_id and rule.from_plan_id != from_plan_id:
            continue
        if rule.from_term and rule.from_term != from_term:
            continue
        if best is None or rule.specificity > best.specificity:
            best = rule
    return best


def open_request(line, dry_run: bool):
    return (PlanChangeRequest.objects.filter(line=line, dry_run=dry_run)
            .exclude(status__in=PlanChangeRequest.TERMINAL).first())


def line_block(line, mode: str) -> tuple[str, str] | None:
    """Why this line can't change plan at all right now, or None."""
    if line.status != Line.Status.ACTIVE:
        return _LINE_STATUS_BLOCKS.get(line.status, NOT_ACTIVE)
    if line_lock.security_hold(line) is not None:  # lost / stolen report (CT-004)
        return "line_security_hold", line_lock.SECURITY_HOLD_MESSAGE
    if open_request(line, mode == DRY_RUN) is not None:
        return CHANGE_SCHEDULED
    held = line_lock.current_lock(line)
    if held is not None and mode != DRY_RUN:
        return "line_busy", line_lock.conflict_message(held.operation)
    if mode != DRY_RUN and line_lock.open_port_request(line) is not None:
        return "line_busy", line_lock.PORT_IN_PROGRESS_MESSAGE
    return None


@dataclass
class Option:
    plan: Plan
    term: str
    price: Decimal
    price_difference: Decimal | None
    eligible: bool
    reason_code: str = ""
    reason: str = ""
    rule: object = None


@dataclass
class Assessment:
    line: Line
    mode: str
    block: tuple[str, str] | None
    commercial: ledger.CommercialStatus
    policy: PlanChangePolicy | None
    from_term: str
    options: list[Option] = field(default_factory=list)

    @property
    def current_price(self) -> Decimal | None:
        return self.commercial.record.recurring_price if self.commercial.available else None

    @property
    def terms_available(self) -> list[str]:
        return [t for t in TERM_ORDER if any(o.eligible and o.term == t for o in self.options)]


def _candidate_plans():
    # Student plans need verified eligibility handled elsewhere; plan change
    # offers general plans only for now.
    return Plan.objects.filter(is_active=True, audience=Plan.Audience.GENERAL).order_by("pk")


def assess(line: Line, mode: str, term: str | None = None) -> Assessment:
    commercial = ledger.status(line)
    from_term = (commercial.record.term if commercial.record and commercial.record.term else line.term) or ""
    result = Assessment(line=line, mode=mode, block=line_block(line, mode), commercial=commercial,
                        policy=policy_for(mode), from_term=from_term)
    terms = [term] if term in Term.values else list(TERM_ORDER)
    for plan in _candidate_plans():
        for t in terms:
            price = term_price(plan, t)
            if price is None:
                continue
            diff = (price - result.current_price) if result.current_price is not None else None
            result.options.append(_option(result, plan, t, price, diff))
    return result


def _option(result: Assessment, plan, term, price, diff) -> Option:
    def no(code_reason):
        return Option(plan, term, price, diff, False, code_reason[0], code_reason[1])

    if plan.pk == result.line.plan_id and term == result.from_term:
        return no(UNCHANGED)
    if result.block:
        return no(result.block)
    if result.policy is None:
        return no(NO_POLICY)
    if not result.commercial.available:
        return no(("contact_support", result.commercial.customer_message))
    rule = match_rule(result.policy, result.line.plan_id, result.from_term, plan.pk, term)
    if rule is None:
        return no(NOT_OFFERED)
    if not rule.allowed:
        return Option(plan, term, price, diff, False, rule.reason_code or "not_offered",
                      rule.customer_reason or NOT_OFFERED[1], rule)
    return Option(plan, term, price, diff, True, rule=rule)
