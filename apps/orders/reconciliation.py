"""Historical orders → Line: read-only inventory and reconciliation report.

Change plan CTO Addendum V1.1 §02: authorised now as a READ-ONLY report
covering order provenance, the authenticated user-ID relationship,
Transatel subscription identity, activation status, duplicates, conflicts
and commercial-data gaps. NOT authorised: bulk backfill, email matching,
guessed owners or showing unresolved orders to customers.

So this module:
* never writes: the whole build runs in a transaction that is always rolled
  back, and nothing in it saves a row;
* never contacts Transatel unless asked (`check_supplier`), and then only
  reads a subscriber's status;
* never uses email to decide anything, and puts no emails or names in the
  output: identifiers are masked (ICCID last 4, MSISDN last 3), people are
  internal account IDs.

One row per sold SIM, plus one per paid website order that never got a SIM
(e.g. the orders affected by the 1 Dec 2026 incident). Each row gets one
category, worst first:

    CONFLICT                 owners disagree or a SIM appears in more than one order
    ALREADY_LINKED           a live Line already exists (no action needed)
    NOT_ACTIVATED            paid / ordered but the SIM isn't activated
    CANDIDATE_VERIFIED_OWNER activated, authenticated buyer, no Line yet: could be
                             part of a separately approved, evidence-based backfill
    GUEST_OR_UNVERIFIED      no authenticated owner: stays with the supervised claim process
    NO_ORDER_RECORD          activated SIM with no order rows at all

Each row also gets an ownership class (five-line limit, CTO Addendum V1.4
§05), which says whether the record may count towards an account's limit.
Only VERIFIED_ACCOUNT_OWNED may; nothing here links anything automatically:

    VERIFIED_ACCOUNT_OWNED   a server-side record proves the account (authenticated
                             buyer, or a live Line from a verified process)
    UNCLAIMED_GUEST          bought as a guest on the website; only the verified
                             claim process can attach it to an account
    CONFLICTED               the evidence disagrees (see CONFLICT)
    MISSING_EVIDENCE         no reliable owner record: old open-endpoint orders
                             (unverified user_id text only) or no order rows at all
"""

from __future__ import annotations

import csv
from collections import Counter, defaultdict
from dataclasses import dataclass, field

from django.db import transaction
from django.utils.dateparse import parse_date

from apps.add_line.models import AddLineOrder, Line, LineClaim
from apps.line_ledger import services as ledger
from apps.line_ledger.models import LineCommercialRecord
from apps.sims.models import Order as SimOrder
from apps.sims.models import Sim

from .line_sync import _cart_line
from .models import CheckoutPayment
from .sim_fulfilment import sim_plan_lines

CATEGORIES = (
    "CONFLICT", "ALREADY_LINKED", "NOT_ACTIVATED", "CANDIDATE_VERIFIED_OWNER", "GUEST_OR_UNVERIFIED",
    "NO_ORDER_RECORD",
)

VERIFIED_ACCOUNT_OWNED = "VERIFIED_ACCOUNT_OWNED"
UNCLAIMED_GUEST = "UNCLAIMED_GUEST"
CONFLICTED = "CONFLICTED"
MISSING_EVIDENCE = "MISSING_EVIDENCE"
OWNERSHIP_CLASSES = (VERIFIED_ACCOUNT_OWNED, UNCLAIMED_GUEST, CONFLICTED, MISSING_EVIDENCE)

COLUMNS = (
    "category", "ownership_class", "reasons", "row_type", "order_reference", "order_source", "order_created",
    "payment_status", "payment_sim_status", "authenticated_user_id", "unverified_user_id", "user_ids_agree",
    "sim_id", "iccid_last4", "msisdn_last3", "sim_type", "inventory", "provisioning_status", "activated_on",
    "activation_reference_present", "supplier_subscriber_present", "supplier_status",
    "orders_listing_this_sim", "live_line_id", "live_line_owner_id", "live_line_source", "lines_total",
    "claims", "plan_id", "term", "unit_price", "list_price", "discount_programme", "coupon_discount",
    "verified_ledger_record", "commercial_gaps",
)


def _last(value, n):
    text = str(value or "")
    return text[-n:] if text else ""


def _day(value):
    return value.date().isoformat() if value else ""


def _yes(value):
    return "yes" if value else "no"


@dataclass
class Report:
    rows: list = field(default_factory=list)

    @property
    def by_category(self) -> Counter:
        return Counter(row["category"] for row in self.rows)

    @property
    def by_ownership(self) -> Counter:
        return Counter(row["ownership_class"] for row in self.rows)

    @property
    def by_source(self) -> Counter:
        return Counter(row["order_source"] for row in self.rows)

    def write_csv(self, handle):
        writer = csv.DictWriter(handle, fieldnames=COLUMNS)
        writer.writeheader()
        for row in self.rows:
            writer.writerow(row)


class _Index:
    """Everything the report needs, loaded once."""

    def __init__(self, since=None, until=None):
        payments = CheckoutPayment.objects.all()
        sim_orders = SimOrder.objects.all()
        if since:
            payments, sim_orders = payments.filter(created_at__date__gte=since), sim_orders.filter(
                created_at__date__gte=since)
        if until:
            payments, sim_orders = payments.filter(created_at__date__lte=until), sim_orders.filter(
                created_at__date__lte=until)
        self.payments = {p.order_ref: p for p in payments}
        self.sim_orders = {o.order_reference: o for o in sim_orders}
        refs = set(self.payments) | set(self.sim_orders)
        self.add_line_orders = {o.order_reference: o for o in AddLineOrder.objects.filter(order_reference__in=refs)}

        self.orders_per_iccid = Counter()
        self.assigned = {}
        for order in SimOrder.objects.all():  # duplicates are found across ALL orders, not just the window
            for entry in order.assigned or []:
                if isinstance(entry, dict) and entry.get("iccid"):
                    self.orders_per_iccid[str(entry["iccid"])] += 1
                    if order.order_reference in self.sim_orders:
                        self.assigned[(order.order_reference, str(entry["iccid"]))] = entry

        self.lines = defaultdict(list)
        for line in Line.objects.exclude(sim__isnull=True).only("pk", "sim_id", "owner_id", "status", "source"):
            self.lines[line.sim_id].append(line)
        self.claims = defaultdict(list)
        for claim in LineClaim.objects.exclude(matched_sim__isnull=True).only("matched_sim_id", "owner_id", "status"):
            self.claims[claim.matched_sim_id].append(claim)
        self.verified_lines = set(
            LineCommercialRecord.objects.filter(state="verified").values_list("line_id", flat=True))

        self.sims = list(
            Sim.objects.filter(order_reference__in=refs).exclude(inventory_purpose=Sim.Purpose.SWAP).order_by("pk"))
        if since is None and until is None:
            # Without a window, also activated SIMs whose order rows are missing entirely.
            self.sims += list(Sim.objects.filter(inventory=Sim.Inventory.ACTIVATED)
                              .exclude(order_reference__in=refs).exclude(inventory_purpose=Sim.Purpose.SWAP)
                              .order_by("pk"))


def _source(ref, index: _Index) -> str:
    if ref in index.payments:
        return "website_checkout"
    if ref in index.add_line_orders:
        return "add_a_new_number"
    if ref in index.sim_orders:
        return "sim_order_api"  # order rows from the old open endpoint: owner never verified
    return "no_order_record"


def _owner(ref, index: _Index):
    """Authenticated owner ID from a server-side record, or None. Never from email."""
    payment = index.payments.get(ref)
    if payment is not None:
        return payment.user_id
    al_order = index.add_line_orders.get(ref)
    return al_order.owner_id if al_order is not None else None


def ownership_class(category: str, source: str, owner, has_live_line: bool) -> str:
    """CTO V1.4 §05 class. Decided only from server-side records, never email."""
    if category == "CONFLICT":
        return CONFLICTED
    if owner is not None or has_live_line:
        return VERIFIED_ACCOUNT_OWNED
    if source == "website_checkout":
        return UNCLAIMED_GUEST
    return MISSING_EVIDENCE


def _commercial(payment, entry) -> dict:
    out = {"plan_id": "", "term": "", "unit_price": "", "list_price": "", "discount_programme": "",
           "coupon_discount": ""}
    gaps = []
    cart_line = _cart_line(payment, entry or {}) if payment is not None else None
    if cart_line is None:
        gaps.append("cart_line_unknown")
    else:
        term = ledger.term_for_duration(cart_line.get("duration"))
        coupon = ((payment.payload or {}).get("totals") or {}).get("discount") or ""
        out.update(plan_id=cart_line.get("plan_id") or "", term=term, unit_price=cart_line.get("price", ""),
                   list_price=cart_line.get("list_price", ""),
                   discount_programme=cart_line.get("discount_programme") or "", coupon_discount=coupon)
        if not cart_line.get("plan_id"):
            gaps.append("plan_unknown")
        if not term:
            gaps.append("term_unknown")
        if cart_line.get("discount_programme"):
            gaps.append("discount_recurrence_unknown")
        if coupon not in ("", "0", "0.00", 0, None):
            gaps.append("coupon_allocation_unknown")
    gaps += ["contract_dates_unverified", "renewal_date_unverified"]
    return out | {"commercial_gaps": gaps}


def _sim_row(sim: Sim, index: _Index, supplier_status: str) -> dict:
    ref = sim.order_reference
    payment = index.payments.get(ref)
    sim_order = index.sim_orders.get(ref)
    owner = _owner(ref, index)
    unverified = (sim_order.user_id or "") if sim_order else ""
    agree = "n/a" if owner is None or not unverified else _yes(unverified == str(owner))
    lines = index.lines.get(sim.pk, [])
    live = next((line for line in lines if line.status in Line.CAPACITY_STATUSES), None)
    claims = index.claims.get(sim.pk, [])
    listed_in = index.orders_per_iccid.get(sim.iccid, 0)
    commercial = _commercial(payment, index.assigned.get((ref, sim.iccid)))
    if live is not None and live.pk in index.verified_lines:
        commercial["commercial_gaps"] = [g for g in commercial["commercial_gaps"] if g != "cart_line_unknown"]

    reasons = []
    if live is not None and owner is not None and live.owner_id != owner:
        reasons.append("live line belongs to a different account than the buyer")
    if agree == "no":
        reasons.append("order's user_id text differs from the authenticated buyer")
    if listed_in > 1:
        reasons.append(f"SIM listed in {listed_in} orders")
    if any(c.status == LineClaim.Status.APPROVED and owner is not None and c.owner_id != owner for c in claims):
        reasons.append("an approved claim was made by a different account")

    source = _source(ref, index)
    if reasons:
        category = "CONFLICT"
    elif live is not None:
        category, reasons = "ALREADY_LINKED", ["live line exists"]
    elif sim.inventory != Sim.Inventory.ACTIVATED:
        category, reasons = "NOT_ACTIVATED", [f"SIM inventory is {sim.inventory}"]
    elif source == "no_order_record":
        category, reasons = "NO_ORDER_RECORD", ["activated SIM with no order rows"]
    elif owner is not None:
        category, reasons = "CANDIDATE_VERIFIED_OWNER", ["authenticated buyer, activated, no line"]
    else:
        category = "GUEST_OR_UNVERIFIED"
        reasons = ["guest checkout" if payment is not None else "no authenticated owner on record"]

    return {
        "category": category, "ownership_class": ownership_class(category, source, owner, live is not None),
        "reasons": "; ".join(reasons), "row_type": "sim", "order_reference": ref,
        "order_source": source,
        "order_created": _day(payment.created_at if payment else sim_order.created_at if sim_order else None),
        "payment_status": payment.status if payment else "", "payment_sim_status": payment.sim_status if payment else "",
        "authenticated_user_id": owner if owner is not None else "", "unverified_user_id": unverified,
        "user_ids_agree": agree, "sim_id": sim.pk, "iccid_last4": _last(sim.iccid, 4),
        "msisdn_last3": _last(sim.msisdn, 3), "sim_type": sim.sim_type_key, "inventory": sim.inventory,
        "provisioning_status": sim.provisioning_status, "activated_on": _day(sim.activated_at),
        "activation_reference_present": _yes(sim.activation_transaction_id),
        "supplier_subscriber_present": _yes(sim.subscriber or sim.subscriber_number),
        "supplier_status": supplier_status, "orders_listing_this_sim": listed_in,
        "live_line_id": live.pk if live else "", "live_line_owner_id": live.owner_id if live else "",
        "live_line_source": live.source if live else "", "lines_total": len(lines),
        "claims": ", ".join(sorted(f"{c.status}:{c.owner_id}" for c in claims)),
        **{k: v for k, v in commercial.items() if k != "commercial_gaps"},
        "verified_ledger_record": _yes(live is not None and live.pk in index.verified_lines),
        "commercial_gaps": "; ".join(commercial["commercial_gaps"]),
    }


def _order_without_sim_row(payment: CheckoutPayment) -> dict:
    row = {column: "" for column in COLUMNS}
    row.update({
        "category": "NOT_ACTIVATED",
        "ownership_class": ownership_class("NOT_ACTIVATED", "website_checkout", payment.user_id, False),
        "reasons": "paid website order with SIM plans but no SIM assigned",
        "row_type": "order_without_sim", "order_reference": payment.order_ref, "order_source": "website_checkout",
        "order_created": _day(payment.created_at), "payment_status": payment.status,
        "payment_sim_status": payment.sim_status,
        "authenticated_user_id": payment.user_id if payment.user_id is not None else "",
        "user_ids_agree": "n/a", "lines_total": 0, "orders_listing_this_sim": 0,
        "verified_ledger_record": "no", "commercial_gaps": "no SIM",
    })
    return row


def _supplier_reader(check_supplier: bool, limit: int):
    if not check_supplier:
        return lambda sim: ""
    from apps.sims.transatel import TransatelError, get_service

    service, budget = get_service(), {"left": limit}

    def read(sim):
        if sim.inventory != Sim.Inventory.ACTIVATED or budget["left"] <= 0:
            return ""
        budget["left"] -= 1
        try:  # read-only GET
            data = service.get_subscriber_by_serial(sim.serial_number or sim.iccid) or {}
        except TransatelError as exc:
            return f"read failed ({getattr(exc, 'status_code', '') or 'error'})"
        return str(data.get("status") or "")

    return read


def build(*, since=None, until=None, check_supplier: bool = False, supplier_limit: int = 200) -> Report:
    """Build the report. Guaranteed not to write: everything is rolled back."""
    since = parse_date(since) if isinstance(since, str) else since
    until = parse_date(until) if isinstance(until, str) else until
    report = Report()
    with transaction.atomic():
        index = _Index(since, until)
        read_supplier = _supplier_reader(check_supplier, supplier_limit)
        for sim in index.sims:
            report.rows.append(_sim_row(sim, index, read_supplier(sim)))
        refs_with_sims = {sim.order_reference for sim in index.sims}
        for ref, payment in index.payments.items():
            if (ref not in refs_with_sims and payment.status == CheckoutPayment.STATUS_PAID
                    and sim_plan_lines(payment.payload)):
                report.rows.append(_order_without_sim_row(payment))
        transaction.set_rollback(True)
    report.rows.sort(key=lambda r: (CATEGORIES.index(r["category"]), r["order_created"], str(r["order_reference"])))
    return report
