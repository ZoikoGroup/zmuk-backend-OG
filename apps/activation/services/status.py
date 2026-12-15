"""One status timeline from existing records (CTO ZMUK-ACT-001 sections 03 and 06).

Reads CheckoutPayment, Sim, Line, PortRequest and CT-004 security incidents.
Creates nothing and changes nothing. The only supplier contact is an optional,
cached, read-only subscriber read (ACTIVATION_SUPPLIER_READS_ENABLED) for a
verified order's own SIMs that have no Line yet.

Rules:
* "Active" only from evidence of a Transatel read-back: a Line marked ACTIVE
  (set by the activation read-back) or our own fresh subscriber read. Never
  from a payment, an order, an HTTP 201 or an email (section 06).
* Paid / accepted by Transatel / active / eSIM set-up / number transfer are
  separate facts (A08); the number transfer is its own field.
* Only whitelisted, masked fields leave this module. Guests get no
  identifiers at all; account holders get masked ones for their own lines.
* eSIM credentials never appear here (A11); eSIM buyers are pointed to the
  secure MyZoiko set-up once R2 is live.
"""

import logging
from datetime import timedelta

from django.conf import settings
from django.core.cache import cache
from django.db.models import Q
from django.utils import timezone

from apps.add_line.models import Line, PortRequest
from apps.orders.models import CheckoutPayment
from apps.orders.sim_fulfilment import sim_plan_lines
from apps.sims.credentials import mask_iccid, mask_msisdn
from apps.sims.models import Sim

from ..models import ActivationAssistanceCase

logger = logging.getLogger("apps.activation")

# ── State codes and customer wording (section 06) ───────────────────────────

PAYMENT_IN_PROGRESS = "PAYMENT_IN_PROGRESS"
PAYMENT_NOT_CONFIRMED = "PAYMENT_NOT_CONFIRMED"
NO_SIM_IN_ORDER = "NO_SIM_IN_ORDER"
ORDER_CONFIRMED_CHECKING = "ORDER_CONFIRMED_CHECKING"
NETWORK_PROCESSING = "NETWORK_PROCESSING"
SIM_ACTIVE = "SIM_ACTIVE"
ESIM_SETUP_IN_MYZOIKO = "ESIM_SETUP_IN_MYZOIKO"
CANNOT_CONFIRM = "CANNOT_CONFIRM"
SECURITY_REVIEW = "SECURITY_REVIEW"

MESSAGES = {
    PAYMENT_IN_PROGRESS: "We're still confirming your payment. This usually takes a few minutes.",
    PAYMENT_NOT_CONFIRMED: "We haven't been able to confirm payment for this order yet.",
    NO_SIM_IN_ORDER: "This order doesn't include a SIM.",
    ORDER_CONFIRMED_CHECKING: "Your order is confirmed. We are checking your SIM set-up.",
    NETWORK_PROCESSING: "Our network partner is processing your SIM.",
    SIM_ACTIVE: "Your SIM is active on our network.",
    ESIM_SETUP_IN_MYZOIKO: "Complete your eSIM set-up securely in MyZoiko.",
    CANNOT_CONFIRM: "We cannot confirm your SIM status yet. Our team can help.",
    SECURITY_REVIEW: "Your request needs a security review. Please contact our support team.",
}

# Next actions the page can offer.
NONE = "NONE"
WAIT = "WAIT"
REQUEST_HELP = "REQUEST_HELP"
CONTACT_SUPPORT = "CONTACT_SUPPORT"
SET_UP_ESIM_IN_MYZOIKO = "SET_UP_ESIM_IN_MYZOIKO"

NEXT_ACTION = {
    PAYMENT_IN_PROGRESS: WAIT,
    PAYMENT_NOT_CONFIRMED: CONTACT_SUPPORT,
    NO_SIM_IN_ORDER: NONE,
    ORDER_CONFIRMED_CHECKING: WAIT,
    NETWORK_PROCESSING: WAIT,
    SIM_ACTIVE: NONE,
    ESIM_SETUP_IN_MYZOIKO: SET_UP_ESIM_IN_MYZOIKO,
    CANNOT_CONFIRM: REQUEST_HELP,
    SECURITY_REVIEW: CONTACT_SUPPORT,
}

# Which SIM state decides the order's overall state (most urgent first).
PRECEDENCE = [
    SECURITY_REVIEW, CANNOT_CONFIRM, ORDER_CONFIRMED_CHECKING, NETWORK_PROCESSING,
    ESIM_SETUP_IN_MYZOIKO, SIM_ACTIVE,
]

# Where a state's evidence came from.
SOURCE_LINE = "line"                 # our Line record (ACTIVE only after a read-back)
SOURCE_SUPPLIER_READ = "supplier_read"
SOURCE_ORDER = "order"               # our payment / fulfilment records only

_LIVE_SUPPLIER_STATUSES = {"active", "activated"}
_SHOWN_LINE_STATUSES = (Line.Status.PENDING_ACTIVATION, Line.Status.ACTIVE, Line.Status.SUSPENDED,
                        Line.Status.TERMINATED)
_MAX_SUPPLIER_READS_PER_REQUEST = 5


def _iso(value):
    return value.isoformat() if value else None


# ── Supplier read (optional, read-only, cached) ─────────────────────────────


class _ReadBudget:
    def __init__(self):
        self.left = _MAX_SUPPLIER_READS_PER_REQUEST


def _supplier_live(sim: Sim, budget: _ReadBudget):
    """(live: bool | None, read_at) from a cached read-only subscriber read.

    None when reads are off, the budget is used up, or Transatel didn't answer:
    the caller then falls back to "processing", never to "active".
    """
    if not getattr(settings, "ACTIVATION_SUPPLIER_READS_ENABLED", False):
        return None, None
    key = f"activation:subscriber-read:{sim.pk}"
    cached = cache.get(key)
    if cached is not None:
        return cached["live"], cached["read_at"]
    if budget.left <= 0:
        return None, None
    budget.left -= 1
    from apps.sims.transatel import TransatelError, get_service

    try:
        subscriber = get_service().get_subscriber_by_serial(sim.serial_number or sim.iccid) or {}
    except (TransatelError, Exception) as exc:  # a failed read is "unknown", never an error page
        logger.warning("Activation status: subscriber read failed (%s)", type(exc).__name__)
        return None, None
    live = str(subscriber.get("status", "") or "").strip().lower() in _LIVE_SUPPLIER_STATUSES
    read_at = timezone.now()
    cache.set(key, {"live": live, "read_at": read_at},
              int(getattr(settings, "ACTIVATION_SUPPLIER_READ_CACHE_SECONDS", 600)))
    return live, read_at


# ── Per SIM ─────────────────────────────────────────────────────────────────


def _current_line(sim: Sim) -> Line | None:
    return (Line.objects.filter(sim=sim, status__in=_SHOWN_LINE_STATUSES)
            .order_by("-created_at").first())


def _security_hold(line: Line) -> bool:
    from apps.sim_change.services.incidents import open_incident

    try:
        return open_incident(line) is not None
    except Exception:
        logger.exception("Activation status: security incident check failed")
        return True  # fail closed: show "security review", never "active"


def _number_transfer(line: Line) -> dict | None:
    port = PortRequest.objects.filter(line=line).order_by("-created_at").first()
    if port is None or port.status == PortRequest.Status.CANCELED:
        return None
    if port.status == PortRequest.Status.DONE:
        state = "COMPLETED"
    elif port.status in PortRequest.TERMINAL_STATUSES:
        state = "NEEDS_ATTENTION"
    else:
        state = "IN_PROGRESS"
    return {"type": port.code_type, "state": state}


def _sim_state(sim: Sim, payment: CheckoutPayment, budget: _ReadBudget, account_user=None):
    """(state, source, updated_at, line_or_None_if_not_shareable)."""
    line = _current_line(sim)
    if line is not None and account_user is not None and line.owner_id != account_user.pk:
        # Someone else's line: say nothing about it (no cross-account data).
        return CANNOT_CONFIRM, SOURCE_ORDER, payment.updated_at, None
    if line is not None:
        if _security_hold(line):
            return SECURITY_REVIEW, SOURCE_LINE, line.updated_at, line
        if line.status == Line.Status.ACTIVE:
            return SIM_ACTIVE, SOURCE_LINE, line.activated_at or line.updated_at, line
        if line.status == Line.Status.PENDING_ACTIVATION:
            return NETWORK_PROCESSING, SOURCE_LINE, line.updated_at, line
        return CANNOT_CONFIRM, SOURCE_LINE, line.updated_at, line
    if sim.inventory == Sim.Inventory.ACTIVATED:
        live, read_at = _supplier_live(sim, budget)
        if live:
            return SIM_ACTIVE, SOURCE_SUPPLIER_READ, read_at, None
        return NETWORK_PROCESSING, SOURCE_ORDER, sim.activated_at or payment.updated_at, None
    return CANNOT_CONFIRM, SOURCE_ORDER, payment.updated_at, None


def _esim_step(sim: Sim, state: str) -> str:
    if state == SIM_ACTIVE and sim.is_esim and getattr(settings, "ACTIVATION_ESIM_SECURE_SETUP_ENABLED", False):
        return ESIM_SETUP_IN_MYZOIKO
    return state


# ── Per order ───────────────────────────────────────────────────────────────


def _no_sims_state(payment: CheckoutPayment) -> str:
    if payment.sim_status in (CheckoutPayment.SIM_PENDING, CheckoutPayment.SIM_PROCESSING, CheckoutPayment.SIM_HELD):
        return ORDER_CONFIRMED_CHECKING
    return CANNOT_CONFIRM  # failed / needs review / manual / older order / nothing allocated


def _open_case(subject_key: str):
    case = (ActivationAssistanceCase.objects
            .filter(subject_key=subject_key, status__in=ActivationAssistanceCase.OPEN_STATUSES)
            .order_by("-created_at").first())
    return {"reference": case.reference, "status": case.status} if case else None


def order_status(payment: CheckoutPayment, *, account_user=None) -> dict:
    """The whitelisted status of one website order.

    `account_user` set: the signed-in owner (masked identifiers of their own
    lines, number transfer, claim hint). None: a guest with a verified pass
    (coarse state only, no identifiers).
    """
    budget = _ReadBudget()
    is_guest = account_user is None
    result = {
        "order_ref": payment.order_ref,
        "placed_at": _iso(payment.created_at),
        "sims": [],
    }

    if payment.status != CheckoutPayment.STATUS_PAID:
        state = PAYMENT_IN_PROGRESS if _recent_pending(payment) else PAYMENT_NOT_CONFIRMED
        updated = payment.updated_at
    elif not sim_plan_lines(payment.payload):
        state, updated = NO_SIM_IN_ORDER, payment.updated_at
    else:
        sims = list(Sim.objects.filter(order_reference=payment.order_ref).order_by("pk"))
        if not sims:
            state, updated = _no_sims_state(payment), payment.updated_at
        else:
            states, times = [], [payment.updated_at]
            can_claim = False
            for sim in sims:
                sim_state, source, at, line = _sim_state(sim, payment, budget, account_user)
                sim_state = _esim_step(sim, sim_state)
                states.append(sim_state)
                times.append(at)
                entry = {
                    "sim_type": sim.sim_type_key,
                    "state": sim_state,
                    "message": MESSAGES[sim_state],
                    "source": source,
                    "updated_at": _iso(at),
                }
                if not is_guest:
                    entry["iccid_masked"] = mask_iccid(sim.iccid)
                    if line is not None:
                        entry["number_masked"] = mask_msisdn(line.current_msisdn)
                        entry["number_transfer"] = _number_transfer(line)
                    else:
                        can_claim = True
                result["sims"].append(entry)
            if payment.sim_status in (CheckoutPayment.SIM_REVIEW, CheckoutPayment.SIM_MANUAL):
                states.append(CANNOT_CONFIRM)  # part of the order still needs a person
            state = min(states, key=PRECEDENCE.index)
            updated = max(t for t in times if t)
            if not is_guest:
                result["can_claim"] = can_claim

    result.update({
        "state": state,
        "message": MESSAGES[state],
        "next_action": NEXT_ACTION[state],
        "updated_at": _iso(updated),
        "help_case": _open_case(payment.order_ref),
    })
    if is_guest:
        # Guests manage a SIM through an account; claiming is separate (D5).
        result["create_account_to_manage"] = True
    return result


_MAX_ACCOUNT_ORDERS = 10
# Rows read to find those 10: SIM-less orders are dropped in Python (the SIM
# check reads the payload), so read a few extra.
_ACCOUNT_SCAN_LIMIT = 30


def _pending_cutoff():
    minutes = int(getattr(settings, "ACTIVATION_PENDING_VISIBLE_MINUTES", 30))
    return timezone.now() - timedelta(minutes=minutes)


def _recent_pending(payment: CheckoutPayment) -> bool:
    """A pending checkout young enough that the bank may still be confirming it.

    Every visit to the payment step creates a pending CheckoutPayment; one the
    customer never paid stays pending for ever, so age is what separates
    "payment in progress" from an abandoned checkout.
    """
    return (payment.status == CheckoutPayment.STATUS_PENDING
            and payment.created_at is not None
            and payment.created_at >= _pending_cutoff())


def account_status(user, order_ref: str = "") -> dict:
    """The signed-in customer's own website SIM orders (never another account's).

    Only paid orders, plus pending ones young enough to still be paying, and
    only orders that contain a SIM. Abandoned checkouts and accessory-only
    orders are not something to check here. Lines that didn't come from a
    website order (add a number, claims, Switch) live on the dashboard.
    """
    payments = CheckoutPayment.objects.filter(user=user).filter(
        Q(status=CheckoutPayment.STATUS_PAID)
        | Q(status=CheckoutPayment.STATUS_PENDING, created_at__gte=_pending_cutoff())
    )
    if order_ref:
        payments = payments.filter(order_ref=order_ref)
    scanned = payments.order_by("-created_at")[:_ACCOUNT_SCAN_LIMIT]
    shown = [p for p in scanned if sim_plan_lines(p.payload)][:_MAX_ACCOUNT_ORDERS]
    return {
        "orders": [order_status(p, account_user=user) for p in shown],
        "help_case": _open_case(f"user:{user.pk}"),
    }


def overall_state_for_order(payment: CheckoutPayment, account_user=None) -> str:
    return order_status(payment, account_user=account_user)["state"]
