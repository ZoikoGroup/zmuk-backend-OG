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

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Max
from django.utils import timezone

from apps.add_line.models import AddLineOrder, Term

from .models import AUTOMATIC_PROOF, PART_LABELS, PARTS, REQUIRED_VALUES, EvidenceSource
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


# ── Per-part evidence (CTO V1.2 decision 5.2) ────────────────────────────

VERIFIED, UNVERIFIED, UNKNOWN = "verified", "unverified", "unknown"


def _as_text(value) -> str:
    """Canonical text for pinning evidence to values: 20, 20.0 and 20.00 are
    the same amount (a value read back from the database has the column's
    decimal places, one set in code may not)."""
    if value is None:
        return ""
    if isinstance(value, Decimal):
        return format(value.normalize(), "f")
    return str(value)


def part_values(record: Record, part: str) -> dict:
    return {name: _as_text(getattr(record, name)) for name in PARTS[part]}


def has_values(record: Record, part: str) -> bool:
    return any(getattr(record, name) not in (None, "") for name in PARTS[part])


def evidence_entry(source: str, reference: str, record: Record, part: str, status: str = VERIFIED) -> dict:
    """One part's proof, pinned to the record's current values for that part."""
    return {"status": status, "source": str(source), "reference": (reference or "")[:255],
            "values": part_values(record, part)}


def part_status(record: Record | None, part: str) -> str:
    """verified / unverified / unknown for one part of a record.

    Verified only if the proof is there AND still matches the values: a value
    changed after the evidence was recorded is no longer verified.
    """
    if record is None or not has_values(record, part):
        return UNKNOWN
    entry = (record.attribute_evidence or {}).get(part) or {}
    if (entry.get("status") == VERIFIED and entry.get("source") and entry.get("reference")
            and entry.get("values") == part_values(record, part)):
        return VERIFIED
    return UNVERIFIED


def is_verified(record: Record | None, part: str) -> bool:
    """True when this record is the line's verified version AND the part is proven."""
    return (record is not None and record.state == Record.State.VERIFIED
            and part_status(record, part) == VERIFIED)


def set_evidence(record: Record, part: str, source: str, reference: str) -> None:
    record.attribute_evidence = {**(record.attribute_evidence or {}),
                                 part: evidence_entry(source, reference, record, part)}


def set_finance_evidence(record: Record, references: dict) -> None:
    """Apply what a Finance user entered as proof, part by part (drafts only).

    * A reference given → the part is proven by that Finance evidence.
    * No reference, but proof carried from the previous version that still
      matches the values → kept.
    * Otherwise a part with values is left UNVERIFIED and an empty part has
      no entry (unknown).
    """
    evidence = {}
    current_evidence = record.attribute_evidence or {}
    for part in PARTS:
        if not has_values(record, part):
            continue
        reference = (references.get(part) or "").strip()
        carried = current_evidence.get(part) or {}
        if reference:
            evidence[part] = evidence_entry(EvidenceSource.FINANCE_ENTRY, reference, record, part)
        elif carried.get("values") == part_values(record, part) and carried.get("status") == VERIFIED:
            evidence[part] = carried
        else:
            evidence[part] = evidence_entry(EvidenceSource.FINANCE_ENTRY, "", record, part, status=UNVERIFIED)
    record.attribute_evidence = evidence


def prove_all_with(record: Record, reference: str) -> Record:
    """Finance proof with one reference for every part that has values
    (e.g. one invoice proving the whole record). Drafts / unsaved records only."""
    set_finance_evidence(record, {part: reference for part in PARTS})
    return record


def _evidence_problems(record: Record) -> list[str]:
    out = []
    evidence = record.attribute_evidence or {}
    automatic = record.source in Record.AUTOMATIC_SOURCES
    for part, entry in evidence.items():
        if part not in PARTS:
            out.append(f"unknown evidence part '{part}'")
            continue
        if not isinstance(entry, dict) or entry.get("status") != VERIFIED:
            continue
        label = PART_LABELS[part]
        missing = [name for name in REQUIRED_VALUES[part] if getattr(record, name) in (None, "")]
        if missing:
            out.append(f"{label} is marked verified but {', '.join(missing)} is empty")
        if not entry.get("reference"):
            out.append(f"{label} is marked verified without an evidence reference")
        if automatic and entry.get("source") not in {str(s) for s in AUTOMATIC_PROOF[part]}:
            out.append(f"{label} can't be verified automatically from '{entry.get('source')}'")
    return out


# ── Validation ───────────────────────────────────────────────────────────


def problems(record: Record) -> list[str]:
    """Inconsistencies that stop a record being submitted or approved."""
    out = _evidence_problems(record)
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
    # NO_VERIFIED_RECORD | INCOMPLETE_RECORD | RECONCILIATION_REQUIRED (order
    # discount that can't be split per line without Finance evidence, V1.2 5.4)
    reason_code: str = ""
    missing: list[str] = field(default_factory=list)   # part names (models.PARTS) not verified
    record: Record | None = None

    @property
    def customer_message(self) -> str:
        return "" if self.available else CUSTOMER_MESSAGE


def required_parts(record: Record) -> list[str]:
    """The parts a plan-change quote needs PROVEN (CTO v1.0 A3–A5, V1.2 5.2)."""
    needed = ["price", "term", "vat", "start_date"]
    if record.term == Term.DAYS_30:
        needed.append("renewal_date")               # the real 30-day anchor
    elif record.term in (Term.MONTHS_12, Term.MONTHS_24):
        needed += ["contract_dates", "renewal_date"]
    return needed


def status(line) -> CommercialStatus:
    """Can this line's commercial data support a plan-change quote?

    Every part the quote needs must be verified with its own proof; `missing`
    names the parts that aren't (empty or without proof). Missing data is
    reported, never filled in: the plan-change quote turns `available=False`
    into NOT_AVAILABLE / CONTACT_SUPPORT (V1.1 B1, §04).
    """
    record = current(line)
    if record is None:
        from apps.add_line.models import LineEvent

        if LineEvent.objects.filter(line=line, kind=RECONCILIATION_EVENT).exists():
            return CommercialStatus(available=False, reason_code="RECONCILIATION_REQUIRED")
        return CommercialStatus(available=False, reason_code="NO_VERIFIED_RECORD")
    missing = [part for part in required_parts(record) if part_status(record, part) != VERIFIED]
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


def create_draft(line, *, entered_by, evidence_by_part: dict | None = None, **values) -> Record:
    """New Finance draft. `evidence_by_part` maps a part (models.PARTS) to the
    evidence reference that proves it; parts without one stay unverified."""
    with transaction.atomic():
        line.__class__.objects.select_for_update().get(pk=line.pk)  # serialise version numbers per line
        record = prepare_new(Record(line=line, **values), entered_by=entered_by)
        if evidence_by_part is not None:
            set_finance_evidence(record, evidence_by_part)
        record.save()
    return record


_COPYABLE = tuple(f for f in Record.COMMERCIAL_FIELDS
                  if f not in ("line_id", "source", "source_reference", "evidence_reference", "evidence_note"))


def draft_from_current(line, *, entered_by) -> Record:
    """Start a correction: a new draft pre-filled from the verified record.

    Each part's proof is carried over with it; changing a part's values
    later makes that part unverified until new evidence is entered.
    """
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
        # Re-check every part's proof against the values as they are now.
        set_finance_evidence(record, {})
        record.save(update_fields=["attribute_evidence", "updated_at"])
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


VAT_POLICY_REFERENCE = "UK consumer prices include VAT (company VAT policy)"


def uk_vat_rate() -> Decimal:
    return Decimal(str(getattr(settings, "LEDGER_UK_VAT_RATE_PERCENT", "20"))).quantize(Decimal("0.01"))


def _activation_start(line):
    """The line's start date, only when Transatel has confirmed it live."""
    if line.status == line.__class__.Status.ACTIVE and line.activated_at:
        return timezone.localdate(line.activated_at)
    return None


def _proof_for_automatic(record: Record, proofs: dict) -> None:
    """Record proof for each part an automatic record proves (others: unknown/unverified)."""
    for part, (source, reference) in proofs.items():
        if has_values(record, part):
            set_evidence(record, part, source, reference)


def seed_from_add_line_order(order: AddLineOrder, line=None) -> Record | None:
    """Record what a paid Add a New Number order proves about its line.

    Proven by the order's own server-side quote (CTO V1.2 5.2): the payable
    recurring price, term, VAT and the order's own first-payment promo (an
    Add a New Number order is always one line, so nothing is split). The start
    date is proven only once Transatel has confirmed the line live (otherwise
    `record_activation` adds it later). Contract dates and the renewal date
    are NOT in the order: they stay unknown until Finance verifies them.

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
    quote_vat = _money(quote.get("vat_rate_percent"))
    order_proof = f"{order.order_reference} (quote sha256 {order.quote_hash or 'n/a'})"
    values = dict(
        source=Record.Source.ADD_LINE_ORDER,
        source_reference=order.order_reference,
        evidence_reference=order_proof,
        evidence_note=("Automatic: paid order priced by this backend's server-side quote. Contract dates and "
                       "renewal date are not part of the order and are left for Finance to verify."),
        plan_id=(quote.get("plan") or {}).get("id") or order.plan_id,
        term=term,
        billing_period=Record.BillingPeriod.THIRTY_DAYS if term == Term.DAYS_30 else Record.BillingPeriod.MONTH,
        currency=(quote.get("currency") or order.currency or "GBP").upper(),
        recurring_price=recurring,
        list_price=_money(quote.get("monthly_price")),
        vat_rate_percent=quote_vat if quote_vat is not None else uk_vat_rate(),
        prices_include_vat=True,   # add_line quotes are VAT-inclusive by construction
    )
    if discount:
        values.update(discount_kind=Record.DiscountKind.COUPON, discount_scope=Record.DiscountScope.FIRST_PAYMENT,
                      discount_amount=discount, discount_reference=str(promo.get("code") or "")[:64])
    else:
        values.update(discount_kind=Record.DiscountKind.NONE)

    try:
        with transaction.atomic():  # savepoint: a failure here never breaks fulfilment
            locked_line = line.__class__.objects.select_for_update().get(pk=line.pk)
            if Record.objects.filter(line=line).exists():
                return Record.objects.filter(
                    line=line, source=Record.Source.ADD_LINE_ORDER, source_reference=order.order_reference).first()
            started = _activation_start(locked_line)
            record = Record(line=line, version=_next_version(line), state=Record.State.DRAFT,
                            effective_from=started, **values)
            _proof_for_automatic(record, {
                "price": (EvidenceSource.PAID_ORDER, order_proof),
                "term": (EvidenceSource.PAID_ORDER, order_proof),
                "discount": (EvidenceSource.PAID_ORDER, order_proof),
                "vat": ((EvidenceSource.PAID_ORDER, order_proof) if quote_vat is not None
                        else (EvidenceSource.VAT_POLICY, VAT_POLICY_REFERENCE)),
                "start_date": (EvidenceSource.SUPPLIER_READBACK, f"line activated {locked_line.activated_at}"),
            })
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


RECONCILIATION_EVENT = "ledger_reconciliation_required"


def _mark_reconciliation_required(line, order_reference: str, reason: str) -> None:
    """Record once that this line's price can't be derived from its order.

    CTO V1.2 decision 5.4: no speculative split of an order-level coupon
    across several SIMs. The line stays RECONCILIATION_REQUIRED (customers see
    "contact support") until Finance enters item-level evidence.
    """
    from apps.add_line.models import LineEvent
    from apps.add_line.services import audit

    if LineEvent.objects.filter(line=line, kind=RECONCILIATION_EVENT).exists():
        return
    audit.record(RECONCILIATION_EVENT, line=line, order_ref=order_reference, reason=reason)


def seed_from_main_checkout(line, *, order_reference: str, cart_line: dict, coupon_discount) -> Record | None:
    """Record what a paid website checkout proves about one of its lines.

    Only for a line bought at its plain price: the cart line was priced by the
    server (apps.orders.pricing) and nothing else changed it. When a whole-cart
    coupon or a public sector / student discount applied, how much of it
    recurs isn't recorded anywhere, so nothing is seeded and Finance enters
    the line with evidence (V1.1 B1, V1.2 5.4).

    Proven: price and term (paid order), no discount (paid order), VAT (UK
    consumer prices include VAT: company policy). The line is still pending
    activation here, so the start date is added by `record_activation` once
    Transatel confirms it live. Contract and renewal dates are never in the
    order and stay unknown. Idempotent; never overrides existing records.
    """
    if _money(coupon_discount) not in (None, Decimal("0.00")) or cart_line.get("discount_programme"):
        _mark_reconciliation_required(
            line, order_reference,
            "discount programme on the line" if cart_line.get("discount_programme")
            else "order-level coupon: per-line split not evidenced")
        return None
    term = term_for_duration(cart_line.get("duration"))
    price, list_price = _money(cart_line.get("price")), _money(cart_line.get("list_price"))
    if not term or price is None or price != list_price:
        return None
    order_proof = f"{order_reference} (server-priced checkout line)"
    values = dict(
        source=Record.Source.MAIN_CHECKOUT, source_reference=order_reference,
        evidence_reference=order_proof,
        evidence_note=("Automatic: paid website checkout, plain plan price, no discount; VAT per the UK consumer "
                       "VAT policy. Contract dates and renewal date are not in the order and are left for Finance."),
        plan_id=cart_line.get("plan_id"), term=term,
        billing_period=Record.BillingPeriod.THIRTY_DAYS if term == Term.DAYS_30 else Record.BillingPeriod.MONTH,
        currency="GBP", recurring_price=price, list_price=list_price, discount_kind=Record.DiscountKind.NONE,
        vat_rate_percent=uk_vat_rate(), prices_include_vat=True,  # UK consumer prices include VAT
    )
    try:
        with transaction.atomic():
            locked_line = line.__class__.objects.select_for_update().get(pk=line.pk)
            if Record.objects.filter(line=line).exists():
                return None
            record = Record(line=line, version=_next_version(line), state=Record.State.DRAFT,
                            effective_from=_activation_start(locked_line), **values)
            _proof_for_automatic(record, {
                "price": (EvidenceSource.PAID_ORDER, order_proof),
                "term": (EvidenceSource.PAID_ORDER, order_proof),
                "discount": (EvidenceSource.PAID_ORDER, order_proof),
                "vat": (EvidenceSource.VAT_POLICY, VAT_POLICY_REFERENCE),
                "start_date": (EvidenceSource.SUPPLIER_READBACK, f"line activated {locked_line.activated_at}"),
            })
            found = problems(record)
            if found:
                logger.error("Ledger: checkout %s snapshot inconsistent (%s); nothing seeded",
                             order_reference, "; ".join(found))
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
    the billing side (the approver is the reviewer of record). Proven by the
    change: price, term, no discount (discounts don't transfer, CTO v1.0 A5),
    contract dates and start date. VAT is carried over with its own proof
    (still verified only if it was). The next renewal date stays unknown
    for Finance to verify.
    """
    existing = Record.objects.filter(line=line, source=Record.Source.PLAN_CHANGE, source_reference=reference).first()
    if existing is not None:
        return existing
    base = current(line)
    proof = f"{reference}; billing approval: {evidence}"[:255]
    record = Record(
        line=line, version=_next_version(line), state=Record.State.DRAFT,
        source=Record.Source.PLAN_CHANGE, source_reference=reference,
        evidence_reference=proof,
        evidence_note="Automatic: plan change confirmed by the network and approved by Finance billing.",
        plan=plan, term=term,
        billing_period=Record.BillingPeriod.THIRTY_DAYS if term == Term.DAYS_30 else Record.BillingPeriod.MONTH,
        currency="GBP", recurring_price=recurring_price, list_price=recurring_price,
        discount_kind=Record.DiscountKind.NONE,
        vat_rate_percent=base.vat_rate_percent if base else None,
        prices_include_vat=base.prices_include_vat if base else None,
        contract_start=contract_start, contract_end=contract_end, effective_from=effective_from,
    )
    _proof_for_automatic(record, {part: (EvidenceSource.PLAN_CHANGE, proof)
                                  for part in ("price", "term", "discount", "contract_dates", "start_date")})
    base_vat = (base.attribute_evidence or {}).get("vat") if base else None
    if base_vat and part_status(base, "vat") == VERIFIED and str(base_vat.get("source")) in {
            str(s) for s in AUTOMATIC_PROOF["vat"]}:
        record.attribute_evidence = {**record.attribute_evidence, "vat": base_vat}
    elif base is not None and part_status(base, "vat") == VERIFIED:
        # Finance-verified VAT: carried as-is, re-confirmed by the billing approver.
        set_evidence(record, "vat", EvidenceSource.PLAN_CHANGE, f"{proof}; VAT carried from v{base.version}")
    found = problems(record)
    if found:
        raise LedgerError("INVALID_RECORD", "Plan change ledger record: " + "; ".join(found) + ".")
    record.save()
    _verify(record, reviewer=approver, note=f"Billing approved for {reference}.")
    return record


def record_activation(line) -> Record | None:
    """Add the proven start date once Transatel has confirmed the line live.

    Automatic records are created while the line is still pending, so their
    start date is unknown (a paid order isn't proof of an active line,
    CTO V1.2 §03). When the line goes live this adds a new verified version:
    the same values and proof, plus the start date proven by the read-back.
    Only for lines whose current record is automatic; Finance-entered records
    are never changed without four-eyes review. Idempotent; never raises.
    """
    try:
        with transaction.atomic():
            locked_line = line.__class__.objects.select_for_update().get(pk=line.pk)
            started = _activation_start(locked_line)
            base = current(locked_line)
            if (started is None or base is None or base.source not in Record.AUTOMATIC_SOURCES
                    or part_status(base, "start_date") == VERIFIED):
                return None
            reference = base.source_reference or str(locked_line.uuid)
            if Record.objects.filter(line=locked_line, source=Record.Source.ACTIVATION,
                                     source_reference=reference).exists():
                return None
            values = {name: getattr(base, name) for name in _COPYABLE}
            values.update(effective_from=started)
            record = Record(
                line=locked_line, version=_next_version(locked_line), state=Record.State.DRAFT,
                source=Record.Source.ACTIVATION, source_reference=reference,
                evidence_reference=f"line activated {locked_line.activated_at:%Y-%m-%d %H:%M} UTC",
                evidence_note=f"Automatic: Transatel confirmed the line live; other parts carried from v{base.version}.",
                **values,
            )
            set_evidence(record, "start_date", EvidenceSource.SUPPLIER_READBACK, record.evidence_reference)
            found = problems(record)
            if found:
                logger.error("Ledger: activation version for line %s inconsistent (%s)", locked_line.uuid,
                             "; ".join(found))
                return None
            record.save()
            _verify(record)
    except Exception:
        logger.exception("Ledger: could not record activation for line %s", line.pk)
        return None
    logger.info("Ledger: start date verified for line %s (v%s)", line.pk, record.version)
    return record


def on_line_activated(sender, line, **kwargs):
    record_activation(line)
