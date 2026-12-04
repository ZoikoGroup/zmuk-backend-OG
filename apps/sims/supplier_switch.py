"""Central gate for changes sent to Transatel (CTO directive v1.3, U4/G4).

Every `TransatelService` method that changes something at Transatel calls
`require_writes(purpose, action)` first, whatever started it: the Stripe
webhook, the reconcile job, staff recovery or a retry. Reads are never gated.

    purpose "purchase"  website SIM purchases. Allowed only while the
                        `SupplierWriteSwitch` row for "purchase" is ON.
    purpose "add_line"  Add a New Number. Allowed only while the existing
                        ADD_LINE_SUPPLIER_WRITES_ENABLED setting is True.
    anything else       never allowed.

Fail closed: no switch row, a row switched off, an unreadable database, a
missing setting or an unknown purpose all mean "no writes". The switch only
stops NEW requests; nothing already sent is touched.

Switching is done in Django admin ("Supplier write switches"); every change
records who, when, why and a reference (`set_switch`).
"""

from __future__ import annotations

import logging

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from .transatel.exceptions import SupplierWritesBlocked

logger = logging.getLogger("apps.sims")

PURCHASE = "purchase"
ADD_LINE = "add_line"

MIN_REASON_LENGTH = 10


class SwitchChangeError(ValueError):
    """A switch change was refused (e.g. no reason given)."""


def writes_allowed(purpose: str) -> bool:
    """True only when `purpose` may change something at Transatel right now."""
    if purpose == ADD_LINE:
        return getattr(settings, "ADD_LINE_SUPPLIER_WRITES_ENABLED", False) is True
    if purpose != PURCHASE:
        return False
    from .models import SupplierWriteSwitch

    try:
        return SupplierWriteSwitch.objects.filter(journey=purpose, enabled=True).exists()
    except Exception:  # unreadable switch: treat as off
        logger.exception("Supplier write switch for %s could not be read; treating it as OFF", purpose)
        return False


def require_writes(purpose: str, action: str = "") -> None:
    """Raise `SupplierWritesBlocked` unless `purpose` may write now."""
    if writes_allowed(purpose):
        return
    logger.warning("Blocked Transatel %s for %s: supplier writes are switched off", action or "write", purpose)
    raise SupplierWritesBlocked(
        f"Transatel changes for {purpose} are switched off (supplier write switch); nothing was sent."
    )


def set_switch(journey: str, enabled: bool, *, reason: str, user=None, reference: str = ""):
    """Record a decision to switch `journey` ON or OFF. Returns the switch.

    A reason of at least MIN_REASON_LENGTH characters is required. The change
    and its author are kept in `SupplierWriteSwitchChange`, even when the
    state does not actually change (a confirmed decision is still a decision).
    """
    from .models import SupplierWriteSwitch, SupplierWriteSwitchChange

    reason = (reason or "").strip()
    reference = (reference or "").strip()[:100]
    if len(reason) < MIN_REASON_LENGTH:
        raise SwitchChangeError(f"Give a reason of at least {MIN_REASON_LENGTH} characters.")
    if journey not in dict(SupplierWriteSwitch.JOURNEY_CHOICES):
        raise SwitchChangeError(f"Unknown journey: {journey}")

    with transaction.atomic():
        switch, _ = SupplierWriteSwitch.objects.select_for_update().get_or_create(journey=journey)
        previous = switch.enabled
        switch.enabled = bool(enabled)
        switch.reason = reason
        switch.reference = reference
        switch.changed_by = user if getattr(user, "pk", None) else None
        switch.changed_at = timezone.now()
        switch.save()
        SupplierWriteSwitchChange.objects.create(
            switch=switch,
            previous=previous,
            enabled=switch.enabled,
            reason=reason,
            reference=reference,
            changed_by=switch.changed_by,
            changed_by_name=(user.get_username() if switch.changed_by else ""),
        )

    logger.warning(
        "Supplier write switch %s: %s -> %s by %s",
        journey, "ON" if previous else "OFF", "ON" if switch.enabled else "OFF",
        switch.changed_by.get_username() if switch.changed_by else "system",
    )
    return switch
