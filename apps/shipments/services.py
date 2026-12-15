"""The only way shipments and delivery evidence are written (Returns Addendum v1.1 Q2, Q3).

* `create_shipment` — a parcel with its order items (never more than bought,
  checked under row locks).
* `record_evidence` — an append-only evidence entry. Confidence is worked out
  here, not chosen by staff:
    - COURIER_CONFIRMED: courier proof of delivery, a named staff check of
      courier tracking, or a carrier feed, WITH a consignment and an evidence
      reference (URI or hash). Never "indisputably received".
    - UNVERIFIED: anything else (a raw staff date, a customer acknowledgment).
    - DISPUTED: a customer dispute.
  A second, different reviewer is required (`second_review`) for backdated
  entries, overrides and disputed evidence resolved against the customer.
* `delivery_position(order_item)` — what the evidence says for one item, for
  the advisory deadline calculator. Safe-place, multi-parcel, partial,
  disputed and missing evidence all mean `needs_adjudication`: a person
  decides. Nothing here ever refuses a customer.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date, timedelta
from zoneinfo import ZoneInfo

from django.conf import settings
from django.db import transaction
from django.db.models import Sum
from django.utils import timezone

from apps.orders.models import CheckoutPayment, OrderItem

from .models import DeliveryEvidence, Shipment, ShipmentItem

logger = logging.getLogger("apps.shipments")

UK = ZoneInfo("Europe/London")
RECORD_PERM = "shipments.record_delivery_evidence"
SECOND_REVIEW_PERM = "shipments.second_review_delivery_evidence"

E = DeliveryEvidence
COURIER_SOURCES = {E.Source.COURIER_POD, E.Source.COURIER_TRACKING_CHECK, E.Source.CARRIER_FEED}


class EvidenceRefused(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message


def _staff(user, perm: str) -> bool:
    return bool(user is not None and user.is_authenticated and user.is_active and user.is_staff
                and user.has_perm(perm))


def _require(user, perm: str) -> None:
    if not _staff(user, perm):
        raise EvidenceRefused("NOT_AUTHORISED", "You don't have permission for this delivery evidence action.")


def backdate_threshold() -> timedelta:
    return timedelta(hours=int(getattr(settings, "DELIVERY_EVIDENCE_BACKDATE_HOURS", 72)))


def uk_date(value) -> date:
    return timezone.localtime(value, UK).date()


# ── writes ────────────────────────────────────────────────────────────────


def create_shipment(payment: CheckoutPayment, *, actor, items, carrier: str = "",
                    tracking_reference: str = "", service: str = "") -> Shipment:
    """`items`: iterable of (OrderItem, quantity[, serial_number])."""
    _require(actor, RECORD_PERM)
    items = [tuple(i) + ("",) * (3 - len(i)) for i in items]
    if not items:
        raise EvidenceRefused("NO_ITEMS", "A shipment needs at least one order item.")
    with transaction.atomic():
        ids = sorted({oi.pk for oi, _, _ in items})
        locked = {oi.pk: oi for oi in OrderItem.objects.select_for_update().filter(pk__in=ids).order_by("pk")}
        wanted: dict[int, int] = {}
        for oi, qty, _ in items:
            if oi.pk not in locked or locked[oi.pk].payment_id != payment.pk:
                raise EvidenceRefused("WRONG_ORDER", "An item does not belong to this order.")
            if int(qty) < 1:
                raise EvidenceRefused("BAD_QUANTITY", "Quantities must be at least 1.")
            if locked[oi.pk].kind != OrderItem.Kind.PRODUCT:
                raise EvidenceRefused("NOT_PHYSICAL", "Only physical goods are shipped here.")
            wanted[oi.pk] = wanted.get(oi.pk, 0) + int(qty)
        for pk, qty in wanted.items():
            shipped = ShipmentItem.objects.filter(order_item_id=pk).aggregate(n=Sum("quantity"))["n"] or 0
            if shipped + qty > locked[pk].quantity:
                raise EvidenceRefused("OVER_SHIPPED",
                                      f"Item {locked[pk]} would be shipped {shipped + qty} times; "
                                      f"only {locked[pk].quantity} bought.")
        shipment = Shipment.objects.create(payment=payment, carrier=carrier.strip()[:60],
                                           tracking_reference=tracking_reference.strip()[:120],
                                           service=service.strip()[:80], created_by=actor)
        ShipmentItem.objects.bulk_create([
            ShipmentItem(shipment=shipment, order_item=locked[oi.pk], quantity=int(qty),
                         serial_number=str(serial or "").strip()[:64])
            for oi, qty, serial in items
        ])
    return shipment


def _confidence(kind: str, source: str, *, consignment: str, evidence_uri: str, evidence_hash: str,
                actor) -> str:
    if kind == E.Kind.CUSTOMER_DISPUTE:
        return E.Confidence.DISPUTED
    if (source in COURIER_SOURCES and consignment and (evidence_uri or evidence_hash)
            and (actor is not None or source == E.Source.CARRIER_FEED)):
        return E.Confidence.COURIER_CONFIRMED
    return E.Confidence.UNVERIFIED


def record_evidence(shipment: Shipment, *, kind: str, source: str, occurred_at, actor,
                    consignment: str = "", carrier: str = "", evidence_uri: str = "",
                    evidence_hash: str = "", safe_place: bool = False, note: str = "",
                    checked_at=None, supersedes: DeliveryEvidence | None = None,
                    adverse_to_customer: bool = False) -> DeliveryEvidence:
    """Append one evidence entry. `actor` None only for a customer's own report or a carrier feed."""
    if source not in (E.Source.CUSTOMER, E.Source.CARRIER_FEED):
        _require(actor, RECORD_PERM)
    if kind not in E.Kind.values or source not in E.Source.values:
        raise EvidenceRefused("BAD_INPUT", "Unknown evidence kind or source.")
    now = timezone.now()
    if occurred_at is None or occurred_at > now + timedelta(minutes=5):
        raise EvidenceRefused("BAD_TIME", "The evidence time is missing or in the future.")
    if supersedes is not None and supersedes.shipment_id != shipment.pk:
        raise EvidenceRefused("BAD_INPUT", "Can only supersede evidence of the same shipment.")
    consignment = (consignment or shipment.tracking_reference or "").strip()[:120]

    confidence = _confidence(kind, source, consignment=consignment, evidence_uri=evidence_uri,
                             evidence_hash=evidence_hash, actor=actor)
    reasons = []
    checked_at = checked_at or (now if actor is not None else None)
    if kind == E.Kind.OVERRIDE or supersedes is not None:
        reasons.append("override or correction")
    if adverse_to_customer:
        reasons.append("adverse to the customer")
    if checked_at is not None and checked_at < now - backdate_threshold():
        reasons.append("check recorded as done in the past (backdated)")
    if source == E.Source.STAFF_ENTRY and occurred_at < now - backdate_threshold():
        reasons.append("staff-entered date in the past without courier evidence (backdated)")

    evidence = DeliveryEvidence.objects.create(
        shipment=shipment, kind=kind, source=source, confidence=confidence, occurred_at=occurred_at,
        consignment=consignment, carrier=(carrier or shipment.carrier)[:60],
        evidence_uri=evidence_uri[:500], evidence_hash=evidence_hash[:128], safe_place=bool(safe_place),
        note=note, supersedes=supersedes, checked_by=actor if getattr(actor, "is_authenticated", False) else None,
        checked_at=checked_at,
        second_review=E.SecondReview.PENDING if reasons else E.SecondReview.NOT_REQUIRED,
        second_review_reason="; ".join(reasons)[:200],
    )
    if evidence.effective:
        _apply_status(shipment, evidence)
    return evidence


def second_review(evidence: DeliveryEvidence, *, actor, approve: bool, note: str = "") -> DeliveryEvidence:
    _require(actor, SECOND_REVIEW_PERM)
    with transaction.atomic():
        ev = DeliveryEvidence.objects.select_for_update().get(pk=evidence.pk)
        if ev.second_review != E.SecondReview.PENDING:
            raise EvidenceRefused("NOT_PENDING", "This evidence is not awaiting a second review.")
        if ev.checked_by_id is not None and ev.checked_by_id == actor.pk:
            raise EvidenceRefused("SAME_PERSON", "The second reviewer must be a different person.")
        if not note.strip():
            raise EvidenceRefused("NOTE_REQUIRED", "Give the reason for the second review decision.")
        ev.second_review = E.SecondReview.APPROVED if approve else E.SecondReview.DECLINED
        ev.second_reviewed_by, ev.second_reviewed_at, ev.second_review_note = actor, timezone.now(), note
        ev.save(update_fields=["second_review", "second_reviewed_by", "second_reviewed_at", "second_review_note"])
    if ev.effective:
        _apply_status(ev.shipment, ev)
    return ev


_STATUS_FOR_KIND = {
    E.Kind.DISPATCHED: Shipment.Status.DISPATCHED,
    E.Kind.CARRIER_EVENT: Shipment.Status.IN_TRANSIT,
    E.Kind.DELIVERED: Shipment.Status.DELIVERED,
    E.Kind.FAILED_ATTEMPT: Shipment.Status.DELIVERY_FAILED,
    E.Kind.CUSTOMER_DISPUTE: Shipment.Status.DISPUTED,
}


def _apply_status(shipment: Shipment, evidence: DeliveryEvidence) -> None:
    """Shipment status is a summary for staff; the evidence rows are the record."""
    new = _STATUS_FOR_KIND.get(evidence.kind)
    fields = []
    if evidence.kind == E.Kind.DISPATCHED and shipment.dispatched_at is None:
        shipment.dispatched_at = evidence.occurred_at
        fields.append("dispatched_at")
    if evidence.kind == E.Kind.DISPUTE_RESOLVED:
        new = Shipment.Status.DELIVERED if evidence.confidence == E.Confidence.COURIER_CONFIRMED else None
    if new and shipment.status != new:
        shipment.status = new
        fields.append("status")
    if fields:
        shipment.save(update_fields=fields + ["updated_at"])


# ── reads ─────────────────────────────────────────────────────────────────


@dataclass
class DeliveryPosition:
    state: str                      # courier_confirmed | unverified | disputed | missing | partial
    received_on: date | None        # UK local date of the (last) delivery, if every parcel has one
    needs_adjudication: bool
    reasons: list = field(default_factory=list)
    parcels: int = 0


def _live(evidence: list[DeliveryEvidence]) -> list[DeliveryEvidence]:
    superseded = {e.supersedes_id for e in evidence if e.supersedes_id and e.effective}
    return [e for e in evidence if e.effective and e.pk not in superseded]


def delivery_position(order_item: OrderItem) -> DeliveryPosition:
    links = list(ShipmentItem.objects.filter(order_item=order_item).select_related("shipment"))
    if not links:
        return DeliveryPosition("missing", None, True, ["no shipment recorded for this item"])
    shipped = sum(link.quantity for link in links)
    shipments = {link.shipment_id: link.shipment for link in links}
    reasons, states, dates = [], [], []

    for shipment in shipments.values():
        live = _live(list(shipment.evidence.all()))
        disputes = [e for e in live if e.kind == E.Kind.CUSTOMER_DISPUTE]
        resolutions = [e for e in live if e.kind == E.Kind.DISPUTE_RESOLVED]
        if disputes and not any(r.occurred_at >= max(d.occurred_at for d in disputes) for r in resolutions):
            states.append("disputed")
            reasons.append(f"parcel {shipment.tracking_reference or shipment.pk}: delivery disputed")
            continue
        delivered = [e for e in live if e.kind in (E.Kind.DELIVERED, E.Kind.DISPUTE_RESOLVED, E.Kind.OVERRIDE)]
        if not delivered:
            acks = [e for e in live if e.kind == E.Kind.CUSTOMER_ACK]
            states.append("unverified" if acks else "missing")
            reasons.append(f"parcel {shipment.tracking_reference or shipment.pk}: no delivery evidence"
                           + (" (customer acknowledgment only)" if acks else ""))
            if acks:
                dates.append(uk_date(acks[-1].occurred_at))
            continue
        latest = delivered[-1]
        dates.append(uk_date(latest.occurred_at))
        if latest.safe_place:
            reasons.append(f"parcel {shipment.tracking_reference or shipment.pk}: safe-place delivery")
        if latest.confidence == E.Confidence.COURIER_CONFIRMED:
            states.append("courier_confirmed")
        else:
            states.append("unverified")
            reasons.append(f"parcel {shipment.tracking_reference or shipment.pk}: delivery date is unverified")

    if shipped < order_item.quantity:
        reasons.append(f"only {shipped} of {order_item.quantity} shipped")
        state = "partial"
    elif "disputed" in states:
        state = "disputed"
    elif "missing" in states:
        state = "missing"
    elif "unverified" in states:
        state = "unverified"
    else:
        state = "courier_confirmed"
    if len(shipments) > 1:
        reasons.append("multi-parcel delivery")
    received_on = max(dates) if dates and len(dates) == len(shipments) else None
    needs = state != "courier_confirmed" or len(shipments) > 1 or any("safe-place" in r for r in reasons)
    return DeliveryPosition(state, received_on, needs, reasons, len(shipments))
