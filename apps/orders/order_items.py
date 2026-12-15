"""Immutable OrderItem snapshots for paid checkouts (Returns Addendum v1.1 Q1, Q11).

`record_for_payment(payment, source)` turns the order's stored, server-priced
cart (`CheckoutPayment.payload`) into one OrderItem per cart line. It is:

* idempotent: an order that already has items is left alone;
* deterministic: the same payload always gives the same rows;
* honest: amounts come only from the payload and the charged total. A line
  that can't be read, or an order whose lines don't add up to the amount
  charged, is written with review_status=needs_review and the reason; nothing
  is invented and the payload is never modified.

The live checkout calls it inside its own savepoint from
`views._process_checkout_payment`, and any error is swallowed there, so a
snapshot problem can never stop a paid order being processed (SIMs, receipt).
`manage.py backfill_order_items` uses the same code for historical orders.

Coupon allocation (Q11): the order-wide coupon discount is shared across lines
pro rata by line gross, in pence, using the largest-remainder method (ties go
to the earlier line). Delivery is shared the same way (today the checkout has
no delivery charge). VAT is derived at ORDER_ITEM_VAT_RATE_PERCENT from the
VAT-inclusive paid amount and marked as an assumed standard rate in
`provenance` until Finance approves SKU-level VAT (Q11).
"""

from __future__ import annotations

import logging
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from django.conf import settings
from django.db import transaction

from .models import CheckoutPayment, OrderItem

logger = logging.getLogger("apps.orders")

SNAPSHOT_VERSION = 1


class Problem(Exception):
    pass


def _pence(value) -> int:
    """Pounds (str/float/Decimal) → pence; raises Problem if unreadable or negative."""
    if value in (None, ""):
        raise Problem("missing amount")
    try:
        amount = (Decimal(str(value)) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError, TypeError):
        raise Problem(f"unreadable amount {value!r}")
    if amount < 0:
        raise Problem(f"negative amount {value!r}")
    return int(amount)


def _int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def vat_rate() -> Decimal:
    return Decimal(str(getattr(settings, "ORDER_ITEM_VAT_RATE_PERCENT", "20.00")))


def allocate(total: int, weights: list[int]) -> list[int]:
    """Split `total` pence across `weights` pro rata, largest remainder, deterministic.

    Never gives a line more than its own weight (a discount can't exceed the
    line). Returns zeros when there is nothing to share.
    """
    base = sum(weights)
    if total <= 0 or base <= 0:
        return [0] * len(weights)
    total = min(total, base)
    shares, remainders = [], []
    for i, w in enumerate(weights):
        exact = Decimal(total) * Decimal(w) / Decimal(base)
        floor = int(exact)
        shares.append(floor)
        remainders.append((exact - floor, -i))
    left = total - sum(shares)
    for _, neg_i in sorted(remainders, reverse=True):
        if left <= 0:
            break
        i = -neg_i
        if shares[i] < weights[i]:
            shares[i] += 1
            left -= 1
    return shares


def _line_kind(line: dict) -> str:
    kind = line.get("type") or ((line.get("_raw") or {}).get("type") if isinstance(line.get("_raw"), dict) else "")
    if kind == "product":
        return OrderItem.Kind.PRODUCT
    if kind == "plan" or line.get("plan_id") or line.get("simType"):
        return OrderItem.Kind.PLAN
    return OrderItem.Kind.UNKNOWN


def _unit_price(line: dict) -> tuple[int, str]:
    """Unit price charged (before the coupon) and where it came from."""
    if line.get("price") not in (None, ""):
        return _pence(line["price"]), "price"
    if line.get("pricePerUnit") not in (None, ""):
        return _pence(line["pricePerUnit"]), "pricePerUnit"
    qty = _int(line.get("quantity")) or 0
    if line.get("totalPrice") not in (None, "") and qty > 0:
        total = _pence(line["totalPrice"])
        if total % qty:
            raise Problem("totalPrice does not divide evenly by quantity")
        return total // qty, "totalPrice/quantity"
    raise Problem("no unit price in the stored line")


def build(payment: CheckoutPayment, source: str) -> list[OrderItem]:
    """Unsaved OrderItems for `payment` (see module docstring)."""
    from apps.plans.models import Plan
    from apps.products.models import ProductVariant

    data = payment.payload or {}
    cart = data.get("cart") if isinstance(data.get("cart"), list) else []
    rate = vat_rate()
    order_problems: list[str] = []

    rows, seen_ids = [], set()
    for index, line in enumerate(cart):
        problems = []
        if not isinstance(line, dict):
            line = {}
            problems.append("cart line is not an object")
        kind = _line_kind(line)
        if kind == OrderItem.Kind.UNKNOWN:
            problems.append("line type could not be determined")

        quantity = _int(line.get("quantity"))
        if quantity is None or quantity < 1:
            problems.append(f"invalid quantity {line.get('quantity')!r}")
            quantity = 1  # placeholder only; the row is flagged for review

        provenance = {"payload_index": index}
        try:
            unit, unit_source = _unit_price(line)
            provenance["unit_price_from"] = unit_source
        except Problem as exc:
            unit = 0
            problems.append(str(exc))
        try:
            unit_list = _pence(line["list_price"]) if line.get("list_price") not in (None, "") else unit
        except Problem:
            unit_list = unit

        variant = plan = None
        if kind == OrderItem.Kind.PRODUCT:
            vid = _int(line.get("variant_id")) or _int(line.get("id"))
            variant = ProductVariant.objects.filter(pk=vid).first() if vid else None
            if variant is None:
                problems.append(f"product variant {vid!r} not found")
        elif kind == OrderItem.Kind.PLAN:
            pid = _int(line.get("plan_id")) or _int(line.get("id"))
            plan = Plan.objects.filter(pk=pid).first() if pid else None

        origin = str(line.get("cartKey") or line.get("id") or f"line-{index}")[:150]
        if origin in seen_ids:
            origin = f"{origin}#{index}"
        seen_ids.add(origin)

        sku = (variant.sku if variant is not None else "") or str((line.get("metadata") or {}).get("sku") or "")
        rows.append(OrderItem(
            payment=payment, line_no=index, origin_line_id=origin, kind=kind,
            product_variant=variant, plan=plan, sku=sku[:100],
            name=str(line.get("title") or line.get("name") or "")[:255],
            quantity=quantity, currency=payment.currency or "gbp",
            unit_list_pence=unit_list, unit_gross_pence=unit, line_gross_pence=unit * quantity,
            vat_rate=rate, source=source, snapshot_version=SNAPSHOT_VERSION, provenance=provenance,
            review_status=OrderItem.Review.NEEDS_REVIEW if problems else OrderItem.Review.OK,
            review_note="; ".join(problems),
        ))

    if not rows:
        return rows

    # Coupon (Q11): what the server applied at create-intent.
    coupon = data.get("coupon") if isinstance(data.get("coupon"), dict) else None
    try:
        discount = _pence((coupon or {}).get("discount") or data.get("discountAmount") or 0)
    except Problem as exc:
        discount = 0
        order_problems.append(f"coupon discount: {exc}")
    try:
        delivery = _pence(((data.get("totals") or {}).get("shipping")) or 0)
    except Problem as exc:
        delivery = 0
        order_problems.append(f"delivery: {exc}")

    gross = [r.line_gross_pence for r in rows]
    for row, share in zip(rows, allocate(discount, gross)):
        row.discount_pence = share
        row.paid_pence = row.line_gross_pence - share
        row.paid_vat_pence = int((Decimal(row.paid_pence) * rate / (Decimal(100) + rate))
                                 .quantize(Decimal("1"), rounding=ROUND_HALF_UP))
        row.paid_net_pence = row.paid_pence - row.paid_vat_pence
        row.provenance.update({"discount_rule": "pro_rata_gross_largest_remainder",
                               "vat_basis": "assumed_standard_rate"})
    for row, share in zip(rows, allocate(delivery, [r.paid_pence or 1 for r in rows])):
        row.delivery_pence = share

    charged = int(payment.amount_pence or 0)
    built = sum(r.paid_pence + r.delivery_pence for r in rows)
    if built != charged:
        order_problems.append(f"lines add up to {built} but the order was charged {charged} (pence)")
    if order_problems:
        note = "Order: " + "; ".join(order_problems)
        for row in rows:
            row.review_status = OrderItem.Review.NEEDS_REVIEW
            row.review_note = f"{row.review_note}; {note}" if row.review_note else note
    return rows


def record_for_payment(payment: CheckoutPayment, source: str = OrderItem.Source.CHECKOUT) -> int:
    """Write the order's items once. Returns how many were written (0 if already done)."""
    if OrderItem.objects.filter(payment=payment).exists():
        return 0
    rows = build(payment, source)
    if not rows:
        logger.warning("Order %s has no cart lines to snapshot", payment.order_ref)
        return 0
    with transaction.atomic():
        OrderItem.objects.bulk_create(rows)
    if any(r.review_status == OrderItem.Review.NEEDS_REVIEW for r in rows):
        logger.warning("Order items for %s need review: %s", payment.order_ref, rows[0].review_note[:300])
    return len(rows)


def record_safely(payment: CheckoutPayment) -> None:
    """For the live checkout: never raises (Addendum Q1 — never block the order)."""
    if not getattr(settings, "ORDER_ITEMS_ON_PAYMENT_ENABLED", True):
        return
    try:
        with transaction.atomic():  # savepoint: a failure here can't roll back the order
            record_for_payment(payment, OrderItem.Source.CHECKOUT)
    except Exception:
        logger.exception("Order items for %s could not be written; backfill_order_items will retry",
                         payment.order_ref)
