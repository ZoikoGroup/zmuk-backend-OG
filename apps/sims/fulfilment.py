"""Place a SIM order: reserve, assign and activate SIMs on Transatel.

The persist-first-then-activate flow that used to live inside
`api.SimOrderView.post`, moved here unchanged so the server can run it by
itself once a checkout is paid (`apps.orders.sim_fulfilment`) — not only when
a browser calls POST /api/v1/sims/sim-orders/.

Per line item:
    1. reserve `quantity` SIMs of the line's `simType` from inventory;
    2. assign them to `order_reference` (PENDING → RESERVED);
    3. for each SIM: check the subscriber status by serial, activate the SIM
       (or /modify if already active) attaching the plan by its `transatelID`,
       push the customer's contact info, then try to send the eSIM QR / pSIM
       details email straight away (the scheduled commands retry the rest).
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field

from . import reservations, supplier_switch
from .esim import deliver_qr
from .models import Order
from .psim import deliver_details
from .transatel import TransatelError, get_service
from .transatel.exceptions import TransatelAPIError, TransatelNotConfigured
from .transatel.service import build_subscriber_info

logger = logging.getLogger("apps.sims")


@dataclass
class SimOrderResult:
    order: Order | None
    order_reference: str
    assigned: list = field(default_factory=list)
    errors: list = field(default_factory=list)
    # Set when Transatel isn't configured: nothing was reserved or activated.
    not_configured: str = ""
    # Set when the purchase supplier-write switch is off: nothing was saved,
    # reserved or sent (CTO directive v1.3, U4/G4).
    blocked: str = ""
    # ICCIDs whose activation call failed without a clear answer (no response,
    # timeout, or a 5xx). Transatel may still have activated them, so callers
    # must not retry automatically.
    uncertain: list = field(default_factory=list)


def place_sim_order(data: dict, payload=None) -> SimOrderResult:
    """Run the SIM order flow for validated `SimOrderSerializer` data.

    `payload` is what gets stored on `Order.payload` for audit (the raw
    request body for the API; a summary for server-side checkout orders).
    """
    order_reference = data.get("order_reference") or f"ZK-{int(time.time())}"
    country_code = data.get("country_code") or ""

    # Checked first, so a switched-off gate leaves no order row and no held
    # stock behind. The Transatel service checks again on every write.
    if not supplier_switch.writes_allowed(supplier_switch.PURCHASE):
        return SimOrderResult(
            None, order_reference,
            blocked="SIM activations are switched off (supplier write switch). Nothing was reserved or sent.",
        )

    # Build the contact-info block once for the whole order (billing address).
    subscriber_info = build_subscriber_info(data)

    # Recipient for fulfilment emails (eSIM QR / pSIM ICCID-IMSI-MSISDN):
    # the checkout's billing-address email, falling back to the top-level
    # order email if the billing address didn't include one.
    billing = data.get("billing") or {}
    billing_email = billing.get("email") or data.get("email") or ""

    # Save the order as soon as it's received, before touching Transatel,
    # so a durable record exists even if activation fails outright.
    # `update_or_create` makes this idempotent on retried `order_reference`s.
    order, _created = Order.objects.update_or_create(
        order_reference=order_reference,
        defaults={
            "email": data.get("email") or "",
            "billing_email": billing_email,
            "user_id": str(data.get("user_id") or ""),
            "country_code": country_code,
            "payload": payload if payload is not None else {},
            "subscriber": subscriber_info,
            "status": Order.STATUS_RECEIVED,
        },
    )

    try:
        service = get_service()
    except TransatelNotConfigured as exc:
        order.status = Order.STATUS_FAILED
        order.errors = [str(exc)]
        order.save(update_fields=["status", "errors", "updated_at"])
        return SimOrderResult(order, order_reference, errors=[str(exc)], not_configured=str(exc))

    assigned = []
    errors = []
    uncertain = []

    for item in data["items"]:
        sim_type = item["simType"]
        package_code = item["transatelID"]
        quantity = item["quantity"]
        cart_key = item.get("cartKey") or f"{order_reference}-{package_code}"

        # 1) Reserve inventory for this line.
        try:
            sim_ids = reservations.reserve_sims(
                sim_type, quantity, cart_key, session_id=order_reference
            )
        except reservations.InsufficientInventory as exc:
            errors.append(str(exc))
            continue

        # 2) Assign the reserved SIMs to this order.
        sims = reservations.assign_to_order(sim_ids, order_reference)

        # 3) Run the subscriber flow for each SIM.
        for sim in sims:
            serial = sim.serial_number or sim.iccid
            try:
                result = service.activate_order_sim(
                    serial_number=serial,
                    package_code=package_code,
                    order_reference=order_reference,
                    country_code=country_code,
                    subscriber_info=subscriber_info,
                )
                tx_id = result.get("transaction_id", "")
                reservations.mark_activated(sim, transaction_id=tx_id)

                # Persist the MSISDN Transatel reports back, if we didn't
                # already have it from the park import.
                msisdn = result.get("msisdn") or sim.msisdn
                if msisdn and msisdn != sim.msisdn:
                    sim.msisdn = msisdn
                    sim.save(update_fields=["msisdn"])

                contact = result.get("contact")
                contact_status = (
                    contact.get("status") if isinstance(contact, dict) else None
                )
                if contact_status == "error":
                    # Activation succeeded but the contact push failed —
                    # surface it as a soft error without failing the order.
                    errors.append(
                        f"{sim.iccid}: contact-info not updated "
                        f"({contact.get('detail', 'unknown error')})"
                    )
                elif contact_status == "pending":
                    # SIM still provisioning; contact-info deferred, not failed.
                    # Stash the contact block so `push_pending_contact` can
                    # complete it once the SIM goes Active.
                    sim.pending_contact = subscriber_info or None
                    sim.save(update_fields=["pending_contact"])
                    errors.append(
                        f"{sim.iccid}: contact-info deferred "
                        f"(SIM still provisioning — retry once active)"
                    )

                assigned.append({
                    "iccid": sim.iccid,
                    "msisdn": msisdn,
                    "sim_type": sim.sim_type_key,
                    "transatelID": package_code,
                    "transaction_id": tx_id,
                    "prior_status": result.get("prior_status", ""),
                    "post_status": result.get("post_status", ""),
                    "already_active": result.get("already_active", False),
                    "contact_updated": contact_status == "success",
                    "contact_pending": contact_status == "pending",
                    "activation": result.get("activation"),
                    # Which cart line this SIM was bought on (checkout line sync).
                    "cart_key": cart_key,
                })

                # Best-effort: try fetching the eSIM QR right now. Transatel
                # provisioning is async, so this often isn't ready yet —
                # that's fine, it's a no-op ("not_ready") and the scheduled
                # `python manage.py send_esim_qr` run picks it up shortly
                # after. This is purely an optimisation so the QR can show
                # up immediately when Transatel happens to be fast; never
                # let it fail the order.
                if sim.is_esim:
                    try:
                        deliver_qr(service, sim)
                    except Exception:
                        logger.warning(
                            "Inline eSIM QR fetch failed for %s; "
                            "will retry via send_esim_qr.", sim.iccid,
                            exc_info=True,
                        )
                else:
                    # pSIM: ICCID/IMSI/MSISDN are already on the row, so
                    # this can be sent right away — no async profile to
                    # wait on. Best-effort, same as the eSIM QR above:
                    # never let it fail the order; `send_psim_details`
                    # picks up anything missed (e.g. no billing_email
                    # yet) on its next scheduled run.
                    try:
                        deliver_details(sim)
                    except Exception:
                        logger.warning(
                            "Inline pSIM details email failed for %s; "
                            "will retry via send_psim_details.", sim.iccid,
                            exc_info=True,
                        )
            except TransatelError as exc:
                logger.error("Activation failed for %s: %s", serial, exc)
                # Activation failed — don't strand the SIM in RESERVED.
                # Return it to sellable stock so a retry (or another order)
                # can use it, and so failed attempts don't leak inventory.
                reservations.return_to_stock([sim])
                errors.append(f"{sim.iccid}: {exc}")
                code = getattr(exc, "status_code", 0) if isinstance(exc, TransatelAPIError) else 0
                if isinstance(exc, TransatelAPIError) and (code is None or code >= 500):
                    uncertain.append(sim.iccid)

    if not assigned:
        order.status = Order.STATUS_FAILED
    else:
        order.status = Order.STATUS_PARTIAL if errors else Order.STATUS_COMPLETED
    order.assigned = assigned
    order.errors = errors
    order.save(update_fields=["status", "assigned", "errors", "updated_at"])

    return SimOrderResult(order, order_reference, assigned=assigned, errors=errors, uncertain=uncertain)
