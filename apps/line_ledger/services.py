"""Line commercial ledger: entry, four-eyes review, status and seeding.

* `create_draft` / `draft_from_current` — Finance starts a new version.
* `submit` — the person who entered it sends it for review, with evidence.
* `approve` / `reject` — a DIFFERENT person with the reviewer permission
  decides (V1.1 B1). Approval supersedes the line's previous verified record.
* `status` — whether a line's verified data is complete enough to quote a
  plan change. Anything missing → CONTACT_SUPPORT; nothing is ever guessed.
* `seed_from_add_line_order` — automatic, idempotent snapshot of a paid
  Add a New Number (or Switch & Save) order, connected to add_line's
  `line_created` signal in LineLedgerConfig.ready.
"""

import logging
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation

from django.db import IntegrityError, transaction
from django.db.models import Max
from django.utils import timezone

from apps.add_line.models import AddLineOrder, Term

from .models import LineCommercialRecord as Record

logger = logging.getLogger("apps.line_ledger")

ENTER_PERM = "line_ledger.enter_commercial_record"
REVIEW_PERM = "line_ledger.review_commercial_record"

CUSTOMER_MESSAGE = "We can't show plan change prices for this number online yet. Please contact our support team."


class LedgerError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


# ── Validation ───────────────────────────────────────────────────────────


def problems(record: Record) -> list[str]:
    """Inconsistencies that stop a record being submitted or approved."""
    out = []
    if record.recurring_price is not None and record.recurring_price < 0:
        out.append("recurring price can't be negative")
    if record.vat_rate_percent is not None and not (0 <= record.vat_rate_percent <= 100):
        out.append("VAT rate must be between 0 and 100")
    if record.contract_start and record.contract_end and record.contract_end <= record.contract_start:
        out.append("contract end must be after contract start")
    if record.term == Term.DAYS_30 and (record.contract_start or record.contract_end):
        out.append("a 30-day plan has no minimum term: leave the contract dates empty")
    if record.term == Term.DAYS_30 and record.billing_period == Record.BillingPeriod.MONTH:
        out.append("a 30-day plan is billed every 30 days, not every calendar month")
    has_discount = record.discount_kind not in ("", Record.DiscountKind.NONE)
    if has_discount and (record.discount_amount is None or not record.discount_scope):
        out.append("a discount needs its amount and whether it applies to the first payment or every payment")
    if not has_discount and (record.discount_amount is not None or record.discount_scope or record.discount_reference):
        out.append("discount details entered but the discount kind is empty or 'No discount'")
    if record.discount_amount is not None and record.discount_amount < 0:
        out.append("discount amount can't be negative")
    if record.currency != "GBP":
        out.append("only GBP is supported")
    if record.source == Record.Source.FINANCE_ENTRY:
        if not record.evidence_reference.strip():
            out.append("evidence reference is required")
        if not record.evidence_note.strip():
            out.append("evidence note is required")
    return out


# ── Reading ─────────────────────────────────────────────────────────────


def current(line) -> Record | None:
    """The line's verified record, or None."""
    return Record.objects.filter(line=line, state=Record.State.VERIFIED).first()


@dataclass
class CommercialStatus:
    available: bool
    reason_code: str = ""                 # NO_VERIFIED_RECORD | INCOMPLETE_RECORD
    missing: list[str] = field(default_factory=list)
    record: Record | None = None

    @property
    def customer_message(self) -> str:
        return "" if self.available else CUSTOMER_MESSAGE


def required_fields(record: Record) -> list[str]:
    """What a plan-change quote needs from this record (CTO v1.0 A3–A5, §06)."""
    needed = ["recurring_price", "term", "billing_period", "vat_rate_percent", "prices_include_vat",
              "effective_from"]
    if record.term == Term.DAYS_30:
        needed.append("next_renewal_date")          # the real 30-day anchor
    elif record.term in (Term.MONTHS_12, Term.MONTHS_24):
        needed += ["contract_start", "contract_end", "next_renewal_date"]
    return needed


def _is_missing(record: Record, name: str) -> bool:
    value = getattr(record, name)
    return value is None or value == ""


def status(line) -> CommercialStatus:
    """Can this line's commercial data support a plan-change quote?

    Missing data is reported, never filled in: the plan-change quote turns
    `available=False` into NOT_AVAILABLE / CONTACT_SUPPORT (V1.1 B1, §04).
    """
    record = current(line)
    if record is None:
        return CommercialStatus(available=False, reason_code="NO_VERIFIED_RECORD")
    missing = [name for name in required_fields(record) if _is_missing(record, name)]
    if missing:
        return CommercialStatus(available=False, reason_code="INCOMPLETE_RECORD", missing=missing, record=record)
    return CommercialStatus(available=True, record=record)


# ── Finance entry and four-eyes review ───────────────────────────────────


def _next_version(line) -> int:
    return (Record.objects.filter(line=line).aggregate(v=Max("version"))["v"] or 0) + 1


def _require(user, perm, what):
    if user is None or not user.is_authenticated or not user.has_perm(perm):
        raise LedgerError("PERMISSION_DENIED", f"You don't have permission to {what}.")


def prepare_new(record: Record, *, entered_by) -> Record:
    """Fill the server-controlled fields of a new Finance draft (used by admin)."""
    _require(entered_by, ENTER_PERM, "enter commercial records")
    record.source = Record.Source.FINANCE_ENTRY
    record.state = Record.State.DRAFT
    record.entered_by = entered_by
    record.version = _next_version(record.line)
    return record


def create_draft(line, *, entered_by, **values) -> Record:
    with transaction.atomic():
        line.__class__.objects.select_for_update().get(pk=line.pk)  # serialise version numbers per line
        record = prepare_new(Record(line=line, **values), entered_by=entered_by)
        record.save()
    return record


_COPYABLE = tuple(f for f in Record.COMMERCIAL_FIELDS
                  if f not in ("line_id", "source", "source_reference", "evidence_reference", "evidence_note"))


def draft_from_current(line, *, entered_by) -> Record:
    """Start a correction: a new draft pre-filled from the verified record."""
    base = current(line)
    values = {name: getattr(base, name) for name in _COPYABLE} if base else {}
    return create_draft(line, entered_by=entered_by, **values)


def submit(record: Record, *, by) -> Record:
    _require(by, ENTER_PERM, "submit commercial records")
    with transaction.atomic():
        record = Record.objects.select_for_update().get(pk=record.pk)
        if record.state != Record.State.DRAFT:
            raise LedgerError("NOT_DRAFT", "Only a draft can be submitted for review.")
        if record.entered_by_id != by.pk:
            raise LedgerError("NOT_AUTHOR", "Only the person who entered this record can submit it.")
        found = problems(record)
        if found:
            raise LedgerError("INVALID_RECORD", "Fix before submitting: " + "; ".join(found) + ".")
        record.state = Record.State.PENDING_REVIEW
        record.submitted_at = timezone.now()
        record.save(update_fields=["state", "submitted_at", "updated_at"])
    return record


def _check_reviewer(record: Record, reviewer):
    _require(reviewer, REVIEW_PERM, "review commercial records")
    if record.state != Record.State.PENDING_REVIEW:
        raise LedgerError("NOT_PENDING", "Only a record waiting for review can be approved or rejected.")
    if reviewer.pk == record.entered_by_id:
        raise LedgerError("SAME_PERSON", "A second person must review this record: you entered it.")


def approve(record: Record, *, reviewer, note: str = "") -> Record:
    with transaction.atomic():
        record = Record.objects.select_for_update().get(pk=record.pk)
        _check_reviewer(record, reviewer)
        found = problems(record)
        if found:
            raise LedgerError("INVALID_RECORD", "Can't approve: " + "; ".join(found) + ".")
        _verify(record, reviewer=reviewer, note=note)
    return record


def reject(record: Record, *, reviewer, note: str) -> Record:
    if not (note or "").strip():
        raise LedgerError("NOTE_REQUIRED", "Say why the record is rejected.")
    with transaction.atomic():
        record = Record.objects.select_for_update().get(pk=record.pk)
        _check_reviewer(record, reviewer)
        record.state = Record.State.REJECTED
        record.reviewed_by = reviewer
        record.reviewed_at = timezone.now()
        record.review_note = note.strip()
        record.save(update_fields=["state", "reviewed_by", "reviewed_at", "review_note", "updated_at"])
    return record


def _verify(record: Record, *, reviewer=None, note: str = ""):
    """Make `record` the line's verified version (caller holds a transaction)."""
    previous = Record.objects.select_for_update().filter(
        line_id=record.line_id, state=Record.State.VERIFIED).exclude(pk=record.pk).first()
    if previous is not None:
        previous.state = Record.State.SUPERSEDED
        previous.save(update_fields=["state", "updated_at"])
    record.state = Record.State.VERIFIED
    record.reviewed_by = reviewer
    record.reviewed_at = timezone.now()
    if note:
        record.review_note = note.strip()
    record.save(update_fields=["state", "reviewed_by", "reviewed_at", "review_note", "updated_at"])
    if previous is not None:
        previous.superseded_by = record
        previous.save(update_fields=["superseded_by", "updated_at"])


# ── Automatic snapshots of paid orders ───────────────────────────────────


def _money(value) -> Decimal | None:
    try:
        return Decimal(str(value)).quantize(Decimal("0.01")) if value not in (None, "") else None
    except (InvalidOperation, ValueError):
        return None


def seed_from_add_line_order(order: AddLineOrder, line=None) -> Record | None:
    """Record what a paid Add a New Number order proves about its line.

    Filled only from the order's own server-side quote: payable recurring
    price, catalogue price at the time, term, VAT, a first-payment promo.
    Contract dates and the renewal date are NOT in the order, so they stay
    empty until Finance verifies them.

    Idempotent, and never overrides a line that already has ledger records.
    Returns the record, or None when nothing was (or could be) seeded.
    """
    line = line or order.line
    if line is None or order.payment_status != AddLineOrder.PaymentStatus.PAID:
        return None
    quote = order.quote or {}
    recurring = _money(quote.get("recurring_amount"))
    term = quote.get("term") or order.term
    if recurring is None or term not in Term.values:
        logger.warning("Ledger: order %s has no usable quote; nothing seeded", order.order_reference)
        return None

    promo = quote.get("promo") or {}
    discount = _money(promo.get("discount")) if promo else None
    values = dict(
        source=Record.Source.ADD_LINE_ORDER,
        source_reference=order.order_reference,
        evidence_reference=f"{order.order_reference} (quote sha256 {order.quote_hash or 'n/a'})",
        evidence_note=("Automatic: paid order priced by this backend's server-side quote. Contract dates and "
                       "renewal date are not part of the order and are left for Finance to verify."),
        plan_id=(quote.get("plan") or {}).get("id") or order.plan_id,
        term=term,
        billing_period=Record.BillingPeriod.THIRTY_DAYS if term == Term.DAYS_30 else Record.BillingPeriod.MONTH,
        currency=(quote.get("currency") or order.currency or "GBP").upper(),
        recurring_price=recurring,
        list_price=_money(quote.get("monthly_price")),
        vat_rate_percent=_money(quote.get("vat_rate_percent")),
        prices_include_vat=True,   # add_line quotes are VAT-inclusive by construction
        effective_from=timezone.localdate(order.paid_at) if order.paid_at else None,
    )
    if discount:
        values.update(discount_kind=Record.DiscountKind.COUPON, discount_scope=Record.DiscountScope.FIRST_PAYMENT,
                      discount_amount=discount, discount_reference=str(promo.get("code") or "")[:64])
    else:
        values.update(discount_kind=Record.DiscountKind.NONE)

    try:
        with transaction.atomic():  # savepoint: a failure here never breaks fulfilment
            line.__class__.objects.select_for_update().get(pk=line.pk)
            if Record.objects.filter(line=line).exists():
                return Record.objects.filter(
                    line=line, source=Record.Source.ADD_LINE_ORDER, source_reference=order.order_reference).first()
            record = Record(line=line, version=_next_version(line), state=Record.State.DRAFT, **values)
            found = problems(record)
            if found:
                logger.error("Ledger: order %s snapshot inconsistent (%s); nothing seeded",
                             order.order_reference, "; ".join(found))
                return None
            record.save()
            _verify(record)
    except IntegrityError:
        return Record.objects.filter(
            line=line, source=Record.Source.ADD_LINE_ORDER, source_reference=order.order_reference).first()
    logger.info("Ledger: seeded v%s for line %s from %s", record.version, line.uuid, order.order_reference)
    return record


def on_line_created(sender, order, line, **kwargs):
    seed_from_add_line_order(order, line)


_DURATION_TERM = {730: Term.MONTHS_24, 365: Term.MONTHS_12, 30: Term.DAYS_30}


def term_for_duration(duration) -> str:
    try:
        return _DURATION_TERM.get(int(duration), "")
    except (TypeError, ValueError):
        return ""


def seed_from_main_checkout(line, *, order_reference: str, cart_line: dict, coupon_discount) -> Record | None:
    """Record what a paid website checkout proves about one of its lines.

    Only for a line bought at its plain price: the cart line was priced by the
    server (apps.orders.pricing) and nothing else changed it. When a whole-cart
    coupon or a public sector / student discount applied, how much of it
    recurs isn't recorded anywhere, so nothing is seeded and Finance enters
    the line with evidence (V1.1 B1). Contract and renewal dates are never
    in the order and stay empty. Idempotent; never overrides existing records.
    """
    if _money(coupon_discount) not in (None, Decimal("0.00")) or cart_line.get("discount_programme"):
        return None
    term = term_for_duration(cart_line.get("duration"))
    price, list_price = _money(cart_line.get("price")), _money(cart_line.get("list_price"))
    if not term or price is None or price != list_price:
        return None
    values = dict(
        source=Record.Source.MAIN_CHECKOUT, source_reference=order_reference,
        evidence_reference=f"{order_reference} (server-priced checkout line)",
        evidence_note=("Automatic: paid website checkout, plain plan price, no discount. Contract dates, renewal "
                       "date and VAT rate are not in the order and are left for Finance to verify."),
        plan_id=cart_line.get("plan_id"), term=term,
        billing_period=Record.BillingPeriod.THIRTY_DAYS if term == Term.DAYS_30 else Record.BillingPeriod.MONTH,
        currency="GBP", recurring_price=price, list_price=list_price, discount_kind=Record.DiscountKind.NONE,
        prices_include_vat=True,  # UK consumer prices are always VAT-inclusive
    )
    try:
        with transaction.atomic():
            line.__class__.objects.select_for_update().get(pk=line.pk)
            if Record.objects.filter(line=line).exists():
                return None
            record = Record(line=line, version=_next_version(line), state=Record.State.DRAFT, **values)
            if problems(record):
                return None
            record.save()
            _verify(record)
    except IntegrityError:
        return None
    return record


def record_plan_change(line, *, reference: str, approver, plan, term: str, recurring_price: Decimal,
                       effective_from, contract_start=None, contract_end=None, evidence: str = "") -> Record:
    """New verified version after a plan change became EFFECTIVE.

    Called by apps.plan_change inside its transaction, once Finance approved
    the billing side (the approver is the reviewer of record). Carries over
    only what the change doesn't alter (VAT); discounts don't transfer
    (CTO v1.0 A5) and the next renewal date is left for Finance to verify.
    """
    existing = Record.objects.filter(line=line, source=Record.Source.PLAN_CHANGE, source_reference=reference).first()
    if existing is not None:
        return existing
    base = current(line)
    record = Record(
        line=line, version=_next_version(line), state=Record.State.DRAFT,
        source=Record.Source.PLAN_CHANGE, source_reference=reference,
        evidence_reference=f"{reference}; billing approval: {evidence}"[:255],
        evidence_note="Automatic: plan change confirmed by the network and approved by Finance billing.",
        plan=plan, term=term,
        billing_period=Record.BillingPeriod.THIRTY_DAYS if term == Term.DAYS_30 else Record.BillingPeriod.MONTH,
        currency="GBP", recurring_price=recurring_price, list_price=recurring_price,
        discount_kind=Record.DiscountKind.NONE,
        vat_rate_percent=base.vat_rate_percent if base else None,
        prices_include_vat=base.prices_include_vat if base else None,
        contract_start=contract_start, contract_end=contract_end, effective_from=effective_from,
    )
    found = problems(record)
    if found:
        raise LedgerError("INVALID_RECORD", "Plan change ledger record: " + "; ".join(found) + ".")
    record.save()
    _verify(record, reviewer=approver, note=f"Billing approved for {reference}.")
    return record
