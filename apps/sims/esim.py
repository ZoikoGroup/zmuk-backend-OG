"""eSIM QR delivery: fetch the QR/LPA profile, store it on the SIM, email it.

Used both by the `send_esim_qr` management command (the reliable, scheduled
path) and optionally inline right after activation for immediacy. Idempotent —
once a SIM's QR has been emailed it's skipped, and a not-yet-ready profile is
simply left for the next run.
"""

from __future__ import annotations

import logging

from django.utils import timezone

from .contacts import customer_for
from .credentials import mask_identifier
from .emails import send_esim_qr_email
from .transatel import TransatelError

logger = logging.getLogger("apps.sims")


def _store_qr(sim, qr: dict) -> None:
    sim.esim_activation_code = qr.get("activation_code", "") or ""
    sim.esim_matching_id = qr.get("matching_id", "") or ""
    sim.esim_smdp_address = qr.get("smdp_address", "") or ""
    sim.esim_qr_value = qr.get("qr_code_value", "") or ""
    sim.esim_qr_data_url = qr.get("qr_code_data_url", "") or ""
    sim.esim_qr_status = qr.get("status", "") or ""
    sim.esim_qr_fetched_at = timezone.now()

    update_fields = [
        "esim_activation_code", "esim_matching_id", "esim_smdp_address",
        "esim_qr_value", "esim_qr_data_url", "esim_qr_status", "esim_qr_fetched_at",
    ]

    # No QR PNG file is written any more (CTO Directive 28 Nov 2026, R1/U3):
    # files named by ICCID under media/ were publicly reachable. The email
    # still carries the QR (built from the data URL) until secure retrieval
    # replaces it (R2); stored values are cleaned up under R3.
    sim.save(update_fields=update_fields)


def deliver_qr(service, sim) -> str:
    """Fetch → store → email the eSIM QR for one SIM.

    Returns one of: "sent", "already", "not_esim", "suppressed", "not_ready",
    "no_email", "error:<msg>". Safe to call repeatedly; only sends once.

    "suppressed": the SIM belongs to a SIM type change case (CT-005). Its
    credentials are never fetched, stored on the Sim row or emailed here; the
    customer gets them through the secure setup page instead (Addendum v2.1 A1).
    """
    if sim.esim_qr_emailed:
        return "already"
    if not sim.is_esim:
        return "not_esim"
    from apps.sim_change.services.suppression import is_change_case_sim
    if is_change_case_sim(sim):
        return "suppressed"

    serial = sim.serial_number or sim.iccid
    try:
        qr = service.get_esim_qr(serial)
    except TransatelError as exc:
        logger.warning("eSIM QR lookup failed for SIM %s: %s", mask_identifier(sim.iccid), type(exc).__name__)
        return f"error:{exc}"

    if not qr or not qr.get("qr_code_value"):
        return "not_ready"

    _store_qr(sim, qr)

    email, name = customer_for(sim)
    if not email:
        logger.info("QR ready for SIM %s but no customer email on file yet.", mask_identifier(sim.iccid))
        return "no_email"

    sent = send_esim_qr_email(email, name, sim, sim.order_reference)
    if sent:
        sim.esim_qr_emailed = True
        sim.save(update_fields=["esim_qr_emailed"])
        return "sent"
    return "error:email_send_failed"