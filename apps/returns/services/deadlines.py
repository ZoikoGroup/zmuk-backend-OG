"""Advisory statutory dates (Returns CTO Addendum v1.1, Q10). NEVER a refusal.

Pure functions in UK local calendar dates. Every result carries the inputs it
used ("basis"), and a missing or unverified trigger gives state
"needs_review" instead of a date. Legal signs the decision matrix; these
figures only drive staff alerts and the queue order.

Consumer Contracts Regulations 2013 (distance goods):
* cancellation_ends     — 14 days after the day the goods come into the
                          consumer's physical possession; for several goods
                          delivered separately, the LAST delivery decides.
* return_goods_due      — 14 days after the day the consumer gave notice.
* cancellation_refund_due
                        — if the trader may withhold: 14 days after the earlier
                          of goods received back / proof of return supplied;
                          if not (e.g. the trader offered to collect): 14 days
                          after notice.
Consumer Rights Act 2015 (faulty goods):
* short_term_reject_ends — 30 days beginning the day after the LAST of
                           ownership, delivery and any agreed installation;
                           paused while a requested repair/replacement is
                           awaited, and never fewer than 7 days left after the
                           goods come back.
* rejection_refund_due  — no undue delay, and no later than 14 days after the
                          trader agrees the consumer is entitled.

Special products or incomplete pre-contract information → needs_review for
Legal (`legal_flags`), never an automatic refusal.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from django.utils import timezone

UK = ZoneInfo("Europe/London")
COMPUTED = "computed"
NEEDS_REVIEW = "needs_review"


@dataclass
class Deadline:
    name: str
    due: date | None
    state: str
    basis: dict = field(default_factory=dict)
    note: str = ""

    def as_dict(self) -> dict:
        return {"name": self.name, "due": self.due.isoformat() if self.due else None, "state": self.state,
                "basis": {k: (v.isoformat() if isinstance(v, (date, datetime)) else v)
                          for k, v in self.basis.items()},
                "note": self.note}


def uk_date(value) -> date | None:
    """A datetime → its UK local calendar date; a date is returned as is."""
    if value is None:
        return None
    if isinstance(value, datetime):
        if timezone.is_naive(value):
            value = timezone.make_aware(value, timezone.get_default_timezone())
        return timezone.localtime(value, UK).date()
    return value


def _review(name: str, why: str, **basis) -> Deadline:
    return Deadline(name, None, NEEDS_REVIEW, basis, why)


def cancellation_ends(delivery_dates: list, *, verified: bool, legal_flags=()) -> Deadline:
    name = "cancellation_ends"
    if legal_flags:
        return _review(name, "Legal review: " + ", ".join(legal_flags))
    dates = [uk_date(d) for d in delivery_dates]
    if not dates or any(d is None for d in dates):
        return _review(name, "Delivery date missing for at least one item/parcel.")
    if not verified:
        return _review(name, "Delivery evidence is not courier-confirmed.", last_delivery=max(dates))
    last = max(dates)
    return Deadline(name, last + timedelta(days=14), COMPUTED, {"last_delivery": last, "parcels": len(dates)})


def return_goods_due(notice_at) -> Deadline:
    notice = uk_date(notice_at)
    if notice is None:
        return _review("return_goods_due", "Notice date unknown.")
    return Deadline("return_goods_due", notice + timedelta(days=14), COMPUTED, {"notice": notice})


def cancellation_refund_due(notice_at, *, may_withhold: bool, goods_received_back=None,
                            proof_of_return=None) -> Deadline:
    name = "cancellation_refund_due"
    notice = uk_date(notice_at)
    if not may_withhold:
        if notice is None:
            return _review(name, "Notice date unknown.")
        return Deadline(name, notice + timedelta(days=14), COMPUTED, {"notice": notice, "withholding": False})
    events = [d for d in (uk_date(goods_received_back), uk_date(proof_of_return)) if d is not None]
    if not events:
        return _review(name, "Awaiting goods back or proof of return (refund may be withheld until then).",
                       notice=notice)
    trigger = min(events)
    return Deadline(name, trigger + timedelta(days=14), COMPUTED,
                    {"goods_received_back": uk_date(goods_received_back),
                     "proof_of_return": uk_date(proof_of_return), "withholding": True})


def short_term_reject_ends(*, ownership_on=None, delivered_on=None, installation_needed=False,
                           installed_on=None, delivery_verified: bool = True,
                           repair_waits=(), legal_flags=()) -> Deadline:
    """`repair_waits`: [(requested_on, goods_back_on or None), ...] repair/replacement waiting periods."""
    name = "short_term_reject_ends"
    if legal_flags:
        return _review(name, "Legal review: " + ", ".join(legal_flags))
    triggers = {"ownership": uk_date(ownership_on), "delivery": uk_date(delivered_on)}
    if installation_needed:
        triggers["installation"] = uk_date(installed_on)
    if any(v is None for v in triggers.values()):
        missing = [k for k, v in triggers.items() if v is None]
        return _review(name, f"Start trigger missing: {', '.join(missing)}.", **triggers)
    if not delivery_verified:
        return _review(name, "Delivery evidence is not courier-confirmed.", **triggers)
    start = max(triggers.values())
    due = start + timedelta(days=30)
    paused_days, last_back = 0, None
    for requested, back in repair_waits:
        requested, back = uk_date(requested), uk_date(back)
        if requested is None:
            return _review(name, "A repair/replacement request date is missing.", **triggers)
        if back is None:
            return _review(name, "Period paused: repair/replacement still awaited.", start=start,
                           paused_from=requested)
        paused_days += max((back - requested).days, 0)
        last_back = max(last_back, back) if last_back else back
    due += timedelta(days=paused_days)
    if last_back is not None and (due - last_back).days < 7:
        due = last_back + timedelta(days=7)
    return Deadline(name, due, COMPUTED, {**triggers, "start": start, "paused_days": paused_days,
                                          "last_goods_back": last_back})


def rejection_refund_due(entitlement_agreed_at) -> Deadline:
    agreed = uk_date(entitlement_agreed_at)
    if agreed is None:
        return _review("rejection_refund_due", "Entitlement not agreed yet.")
    return Deadline("rejection_refund_due", agreed + timedelta(days=14), COMPUTED, {"entitlement_agreed": agreed})


# ── for a case ────────────────────────────────────────────────────────────


def for_case(case) -> list[Deadline]:
    """All applicable advisory dates for a ReturnCase, from server-held evidence."""
    from apps.shipments.services import delivery_position

    positions = [delivery_position(item.order_item) for item in case.items.select_related("order_item")]
    verified = bool(positions) and all(p.state == "courier_confirmed" for p in positions)
    deliveries = [p.received_on for p in positions]
    paid_on = getattr(case.payment, "payment_verified_at", None)
    received_back = case.events.filter(kind="logistics", to_status="received").values_list(
        "created_at", flat=True).first()

    out = []
    if case.reason == case.Reason.CHANGE_OF_MIND:
        out.append(cancellation_ends(deliveries, verified=verified))
        out.append(return_goods_due(case.notice_received_at))
        out.append(cancellation_refund_due(case.notice_received_at, may_withhold=True,
                                           goods_received_back=received_back))
    else:
        out.append(short_term_reject_ends(
            ownership_on=paid_on, delivered_on=max(deliveries) if deliveries and None not in deliveries else None,
            delivery_verified=verified,
        ))
        if case.entitlement in (case.Entitlement.UPHELD, case.Entitlement.PARTIALLY_UPHELD) \
                and case.requested_remedy == case.Remedy.REFUND:
            out.append(rejection_refund_due(case.decided_at))
    return out


TRADER_OBLIGATIONS = {"cancellation_refund_due", "rejection_refund_due"}


def next_alert(deadlines: list[Deadline]) -> tuple[date | None, str, bool]:
    """(date, name, any needs_review) for the staff queue: Zoiko's own refund
    deadlines first, otherwise the earliest computed date."""
    # Once a case exists notice was given, so "cancellation_ends" is information
    # (was notice in time?), not something to chase.
    computed = [d for d in deadlines if d.due is not None and d.name != "cancellation_ends"]
    needs = any(d.state == NEEDS_REVIEW for d in deadlines)
    if not computed:
        return None, "", needs
    ours = [d for d in computed if d.name in TRADER_OBLIGATIONS]
    computed = ours or computed
    first = min(computed, key=lambda d: d.due)
    return first.due, first.name, needs
