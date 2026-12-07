"""Per-account line cap and slot holds (decision A2 + five-line limit addendum).

One service for every way a customer gets a line: Add a New Number and the
website checkout both reserve slots here, so they can never together go over
the limit (five-line addendum, 3 Dec 2026, section 02).

What occupies a slot:
  * every line that is pending activation, active or suspended;
  * every HELD `CapacityHold` that has not expired. A hold with
    `expires_at=None` is a paid order waiting for its line and never expires.
Not counted: terminated/cancelled lines, released or consumed holds, guest
orders nobody has claimed, and Switch & Save requests (they are not orders).
A SIM swap keeps the same `Line`, so it is never counted twice.

Reserving locks the user's row before counting, so two checkouts running at
the same time for the same account cannot both take the last slot.
"""

from dataclasses import dataclass
from datetime import timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from ..models import CapacityHold, Line, LineCapOverride


@dataclass(frozen=True)
class CapacityUsage:
    lines: int
    holds: int
    limit: int

    @property
    def used(self) -> int:
        return self.lines + self.holds

    @property
    def remaining(self) -> int:
        return max(0, self.limit - self.used)

    def as_dict(self) -> dict:
        """The counts the customer may see about their own account (addendum 05)."""
        return {"limit": self.limit, "occupied": self.used, "remaining": self.remaining}


class CapacityExceeded(Exception):
    def __init__(self, usage: CapacityUsage, requested: int = 1):
        super().__init__(
            f"Line limit reached ({usage.used}/{usage.limit}, {requested} requested)."
        )
        self.usage = usage
        self.requested = requested


def line_limit(user) -> int:
    override = LineCapOverride.objects.filter(owner=user).only("max_lines").first()
    return override.max_lines if override else settings.MAX_CONSUMER_LINES


def _active_holds(user):
    now = timezone.now()
    return CapacityHold.objects.filter(owner=user, status=CapacityHold.Status.HELD).filter(
        Q(expires_at__isnull=True) | Q(expires_at__gt=now)
    )


def get_usage(user) -> CapacityUsage:
    return CapacityUsage(
        lines=Line.objects.filter(owner=user, status__in=Line.CAPACITY_STATUSES).count(),
        holds=_active_holds(user).count(),
        limit=line_limit(user),
    )


def _lock_account(user) -> None:
    # Serialises reservations for this account (row lock on Postgres; SQLite
    # already serialises writers). Must run inside a transaction.
    get_user_model().objects.select_for_update().only("pk").get(pk=user.pk)


def _expiry(minutes=None):
    return timezone.now() + timedelta(minutes=minutes or settings.LINE_HOLD_MINUTES)


# ── Add a New Number: one slot per order ─────────────────────────────────


def acquire_hold(user) -> CapacityHold:
    """Take one slot for an add-line checkout, or raise `CapacityExceeded`."""
    with transaction.atomic():
        _lock_account(user)
        usage = get_usage(user)
        if usage.remaining <= 0:
            raise CapacityExceeded(usage)
        return CapacityHold.objects.create(owner=user, expires_at=_expiry())


def mark_paid(hold: CapacityHold) -> None:
    """Payment succeeded: keep the slot until fulfilment, without expiry."""
    CapacityHold.objects.filter(pk=hold.pk, status=CapacityHold.Status.HELD).update(
        expires_at=None, updated_at=timezone.now()
    )


def consume_hold(hold: CapacityHold, line: Line | None = None) -> None:
    """The line now exists and counts by itself; retire the hold."""
    CapacityHold.objects.filter(pk=hold.pk, status=CapacityHold.Status.HELD).update(
        status=CapacityHold.Status.CONSUMED, consumed_by=line, updated_at=timezone.now()
    )


def release_hold(hold: CapacityHold, reason: str) -> None:
    CapacityHold.objects.filter(pk=hold.pk, status=CapacityHold.Status.HELD).update(
        status=CapacityHold.Status.RELEASED, release_reason=reason[:64], updated_at=timezone.now()
    )


def release_expired() -> int:
    """Release unpaid Add a New Number holds past their expiry.

    Website-checkout holds are left alone here: they may only be released once
    the payment outcome is known (addendum 02), which the checkout job decides.
    An expired checkout hold already stops counting towards the limit.
    """
    return CapacityHold.objects.filter(
        status=CapacityHold.Status.HELD, expires_at__lte=timezone.now(), checkout_reference=""
    ).update(
        status=CapacityHold.Status.RELEASED, release_reason="expired", updated_at=timezone.now()
    )


# ── Lines created without a reservation (claims) ─────────────────────────


def slot_for_new_line(user, checkout_reference: str = "") -> CapacityHold | None:
    """Make sure a line that didn't go through a checkout may be added.

    Call inside the transaction that creates the line. If the SIM was bought
    on the website by this account and that order still holds a live slot,
    that slot is returned (pass it to `consume_hold` once the line exists, so
    nothing is counted twice). Otherwise the account must have a free slot,
    or `CapacityExceeded` is raised.
    """
    _lock_account(user)
    if checkout_reference:
        hold = _active_holds(user).filter(checkout_reference=checkout_reference).order_by("pk").first()
        if hold is not None:
            return hold
    usage = get_usage(user)
    if usage.remaining <= 0:
        raise CapacityExceeded(usage)
    return None


# ── Accounts already over the limit (addendum 01: flag, never suspend) ───


def over_limit_accounts() -> list[tuple[int, CapacityUsage]]:
    """(account id, usage) for every account holding more lines than its limit."""
    from django.db.models import Count, Min

    floor = settings.MAX_CONSUMER_LINES
    lowest_override = LineCapOverride.objects.aggregate(low=Min("max_lines"))["low"]
    if lowest_override is not None:
        floor = min(floor, lowest_override)
    candidates = (
        Line.objects.filter(status__in=Line.CAPACITY_STATUSES)
        .values("owner").annotate(n=Count("id")).filter(n__gt=floor).values_list("owner", flat=True)
    )
    result = []
    for user in get_user_model().objects.filter(pk__in=list(candidates)).order_by("pk"):
        usage = get_usage(user)
        if usage.used > usage.limit:
            result.append((user.pk, usage))
    return result


OVER_LIMIT_KIND = "account_over_line_limit"


def flag_over_limit_accounts() -> int:
    """Tell Operations/Security about each account above its line limit.

    Once per account per line count: a new alert only if the count rises.
    Nothing is suspended, removed or changed on the account. Returns how many
    accounts were newly flagged.
    """
    from core.notify import notify_team_of_over_limit_account

    from ..models import LineEvent
    from . import audit

    flagged = 0
    for account_id, usage in over_limit_accounts():
        if LineEvent.objects.filter(kind=OVER_LIMIT_KIND, detail__account_id=account_id,
                                    detail__occupied=usage.used).exists():
            continue
        audit.record(OVER_LIMIT_KIND, account_id=account_id, occupied=usage.used, limit=usage.limit)
        notify_team_of_over_limit_account(account_id, usage.used, usage.limit)
        flagged += 1
    return flagged


# ── Refused additions: audited, escalated only on unusual volume ─────────
# CTO V1.4 §6.2: a refusal at the limit is recorded, never emailed one by
# one. Only an account refused unusually often in a short window is
# escalated to Operations (once per window).

REFUSED_KIND = "line_limit_refused"
REFUSALS_ESCALATED_KIND = "line_limit_refusals_escalated"

# Where the refused addition came from (kept in the audit record).
ROUTE_WEBSITE_CHECKOUT = "website_checkout"
ROUTE_ADD_A_NUMBER = "add_a_number"
ROUTE_SWITCH = "switch_and_save"
ROUTE_CLAIM = "claim"


def record_refusal(user, route: str, usage: CapacityUsage | None = None, requested: int = 1, **detail) -> None:
    """Audit one refused addition and escalate unusual volume. Never raises.

    Call it outside any database transaction that is about to be rolled back
    (i.e. after the refusal has left the transaction), or the record is lost.
    """
    import logging

    from . import audit

    try:
        usage = usage or get_usage(user)
        audit.record(
            REFUSED_KIND, actor=user, account_id=user.pk, route=route,
            occupied=usage.used, limit=usage.limit, requested=requested, **detail,
        )
        _escalate_if_unusual(user)
    except Exception:
        logging.getLogger("apps.add_line").exception("Could not record a line-limit refusal for account %s", user.pk)


def _escalate_if_unusual(user) -> None:
    from django.db import transaction as db_transaction

    from core.notify import notify_team_of_repeated_line_limit_refusals

    from ..models import LineEvent
    from . import audit

    threshold = settings.LINE_LIMIT_REFUSAL_ALERT_COUNT
    hours = settings.LINE_LIMIT_REFUSAL_ALERT_HOURS
    if threshold < 1:
        return
    since = timezone.now() - timedelta(hours=hours)
    events = LineEvent.objects.filter(detail__account_id=user.pk, created_at__gte=since)
    count = events.filter(kind=REFUSED_KIND).count()
    if count < threshold or events.filter(kind=REFUSALS_ESCALATED_KIND).exists():
        return
    audit.record(REFUSALS_ESCALATED_KIND, account_id=user.pk, refusals=count, hours=hours)
    account_id = user.pk
    db_transaction.on_commit(lambda: notify_team_of_repeated_line_limit_refusals(account_id, count, hours))


# ── Website checkout: one slot per SIM line in the basket ────────────────


def reserve_for_checkout(user, count: int, checkout_reference: str, minutes=None) -> list[CapacityHold]:
    """Reserve `count` slots for one website checkout — all of them or none.

    Raises `CapacityExceeded` (nothing reserved) if the account has fewer than
    `count` free slots. Calling again for the same checkout returns the slots
    it already holds instead of taking more, so a retry never double-reserves.
    """
    if count < 1:
        return []
    if not checkout_reference:
        raise ValueError("checkout_reference is required")

    with transaction.atomic():
        _lock_account(user)
        existing = list(_active_holds(user).filter(checkout_reference=checkout_reference))
        if len(existing) == count:
            return existing
        # Basket size changed, or the earlier slots expired: give back whatever
        # this checkout still holds and reserve afresh, so it never holds extra.
        release_checkout_holds(checkout_reference, "replaced")

        usage = get_usage(user)
        if usage.remaining < count:
            raise CapacityExceeded(usage, count)
        expires_at = _expiry(minutes)
        return CapacityHold.objects.bulk_create([
            CapacityHold(owner=user, expires_at=expires_at, checkout_reference=checkout_reference)
            for _ in range(count)
        ])


def secure_paid_checkout(user, count: int, checkout_reference: str) -> None:
    """A checkout was paid: make sure it holds `count` live slots, now kept until its lines exist.

    Its own unexpired slots are kept; if they lapsed before payment the slots
    are taken again — but only if the account still has room (re-checked under
    the account lock). Raises `CapacityExceeded` when it does not.
    """
    if count < 1:
        return
    with transaction.atomic():
        _lock_account(user)
        live = list(_active_holds(user).filter(checkout_reference=checkout_reference))
        if len(live) == count:
            keep = [hold.pk for hold in live]
            checkout_holds(checkout_reference).filter(pk__in=keep).update(
                expires_at=None, updated_at=timezone.now()
            )
            checkout_holds(checkout_reference).exclude(pk__in=keep).update(
                status=CapacityHold.Status.RELEASED, release_reason="replaced", updated_at=timezone.now()
            )
            return
        release_checkout_holds(checkout_reference, "replaced")
        usage = get_usage(user)
        if usage.remaining < count:
            raise CapacityExceeded(usage, count)
        CapacityHold.objects.bulk_create([
            CapacityHold(owner=user, expires_at=None, checkout_reference=checkout_reference)
            for _ in range(count)
        ])


def checkout_holds(checkout_reference: str):
    """The still-held slots of one website checkout (expired or not)."""
    return CapacityHold.objects.filter(
        checkout_reference=checkout_reference, status=CapacityHold.Status.HELD
    )


def mark_checkout_paid(checkout_reference: str) -> int:
    """Payment succeeded: keep the checkout's slots until its lines exist."""
    return checkout_holds(checkout_reference).update(expires_at=None, updated_at=timezone.now())


def release_checkout_holds(checkout_reference: str, reason: str) -> int:
    """Give the checkout's slots back (verified cancellation, expiry or payment failure only)."""
    return checkout_holds(checkout_reference).update(
        status=CapacityHold.Status.RELEASED, release_reason=reason[:64], updated_at=timezone.now()
    )


def consume_checkout_hold(checkout_reference: str, line: Line) -> bool:
    """A line was created from this checkout: hand one of its slots to the line.

    Call inside the transaction that creates the line, so the slot is never
    counted twice (once as a hold and once as the line). Returns False when the
    checkout holds no slot (e.g. bought before the limit was enforced).
    """
    with transaction.atomic():
        hold = (
            checkout_holds(checkout_reference).filter(owner_id=line.owner_id)
            .select_for_update().order_by("pk").first()
        )
        if hold is None:
            return False
        CapacityHold.objects.filter(pk=hold.pk).update(
            status=CapacityHold.Status.CONSUMED, consumed_by=line, updated_at=timezone.now()
        )
        return True
