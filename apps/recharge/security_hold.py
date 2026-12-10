"""Security hold on recharge (CT-004 G8 / F2).

A lost or stolen SIM is barred at Transatel, and to Transatel a bar looks
like "suspended", which recharge would otherwise reactivate after payment.
So every recharge step asks `blockers()` first:

* number check and order creation: refuse before any payment is taken;
* reactivation (browser confirm, Stripe webhook, retry job): if a payment
  lands while the line is on hold, nothing is sent to Transatel. The order is
  held for Operations (ON_HOLD_SECURITY), who decide what happens to the
  payment. Nothing is refunded or released automatically.

The customer is never told why: the person asking may be the thief.
"""

import logging

from core.contact import phone as support_phone

logger = logging.getLogger("apps.recharge")

CODE = "SECURITY_HOLD"


def blockers(*, sim_serial="", msisdn="", sim_iccid="") -> list:
    """Reasons this SIM / number may not be reactivated (empty = allowed)."""
    from apps.sim_change.services.incidents import reactivation_blockers

    found = reactivation_blockers(sim_serial=sim_serial, msisdn=msisdn)
    if sim_iccid and sim_iccid != sim_serial:
        found += [r for r in reactivation_blockers(sim_serial=sim_iccid) if r not in found]
    return found


def order_blockers(order) -> list:
    return blockers(sim_serial=order.sim_serial, msisdn=order.msisdn, sim_iccid=order.sim_iccid)


def customer_message() -> str:
    return f"We can't process a recharge for this number online. Please call {support_phone()}."


def paid_message() -> str:
    """For a payment that landed while the SIM was on hold (held for Operations)."""
    return (f"Your payment was received, but we can't complete this recharge online. "
            f"Please call {support_phone()}.")


def refusal_payload() -> dict:
    return {"success": False, "code": CODE, "message": customer_message()}
