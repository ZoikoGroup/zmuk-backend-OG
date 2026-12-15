"""Does the SIM in the customer's hand belong to their paid order? (A06)

* The full ICCID arrives only in a POST body and is compared only with the
  SIMs allocated to that one paid order: never searched across stock or at
  Transatel, never returned, logged or stored.
* The answer is just matched / not matched. A limited number of wrong tries
  per guest pass (ACTIVATION_SIM_MATCH_MAX_ATTEMPTS).
* A match proves nothing more than possession: it doesn't link the SIM to an
  account (claiming stays separate, D5).
"""

import hmac
import re

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from apps.sims.models import Sim

from ..models import OrderAccessGrant

_ALLOCATED = (Sim.Inventory.RESERVED, Sim.Inventory.ACTIVATED)


class SimMatchLimit(Exception):
    """Too many wrong ICCIDs on this pass."""


def normalise_iccid(raw) -> str | None:
    digits = re.sub(r"[\s-]", "", str(raw or ""))
    if not digits.isdigit() or not 18 <= len(digits) <= 22:
        return None
    return digits


def _order_sim(order_ref: str, iccid: str) -> Sim | None:
    found = None
    # Compare against every allocated SIM of the order, in constant time each.
    for sim in Sim.objects.filter(order_reference=order_ref, inventory__in=_ALLOCATED):
        if hmac.compare_digest(sim.iccid.encode(), iccid.encode()):
            found = sim
    return found


def match_for_grant(grant: OrderAccessGrant, iccid: str) -> Sim | None:
    limit = int(getattr(settings, "ACTIVATION_SIM_MATCH_MAX_ATTEMPTS", 5))
    with transaction.atomic():
        locked = OrderAccessGrant.objects.select_for_update().get(pk=grant.pk)
        if locked.sim_match_attempts >= limit:
            raise SimMatchLimit()
        sim = _order_sim(locked.order_ref, iccid)
        if sim is None:
            locked.sim_match_attempts += 1
            locked.save(update_fields=["sim_match_attempts"])
        else:
            locked.sim_matched_at = timezone.now()
            locked.save(update_fields=["sim_matched_at"])
    return sim


def match_for_account(user, order_ref: str, iccid: str) -> Sim | None:
    """Only within the signed-in customer's own order; anything else = no match."""
    from apps.orders.models import CheckoutPayment

    if not CheckoutPayment.objects.filter(order_ref=order_ref, user=user,
                                          status=CheckoutPayment.STATUS_PAID).exists():
        return None
    return _order_sim(order_ref, iccid)
