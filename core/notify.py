"""Internal alerts to the Zoiko team.

Everything here is best-effort: it logs and returns False on any problem and
NEVER raises, so a mail glitch can never break a payment or a webhook.
"""
import logging

from django.conf import settings
from django.core.mail import EmailMessage

logger = logging.getLogger("core.notify")

_FALLBACK = "info@zoikomobile.co.uk"
_ADDRESS_FIELDS = (
    ("Company", "companyName"),
    ("Street", "street"),
    ("House no.", "houseNumber"),
    ("City", "city"),
    ("County/State", "state"),
    ("Postcode", "zip"),
    ("Country", "region"),
    ("Phone", "phone"),
    ("Email", "email"),
)


def purchase_recipients():
    """PURCHASE_NOTIFY_EMAIL (comma-separated), else the info@ mailbox."""
    raw = getattr(settings, "PURCHASE_NOTIFY_EMAIL", "") or _FALLBACK
    return [a.strip() for a in str(raw).replace(";", ",").split(",") if a.strip()]


def _clean(value):
    """One line, no control characters: keeps the email tidy and header-safe."""
    return " ".join(str(value if value is not None else "").split())


def _address_block(title, addr):
    if not isinstance(addr, dict):
        return []
    rows = []
    name = _clean(f"{addr.get('firstName', '')} {addr.get('lastName', '')}")
    if name:
        rows.append(f"  Name: {name}")
    for label, key in _ADDRESS_FIELDS:
        val = _clean(addr.get(key))
        if val:
            rows.append(f"  {label}: {val}")
    return [f"{title}:", *rows, ""] if rows else []


def notify_team_of_purchase(kind, order_ref, customer_email, total,
                            items=None, billing=None, shipping=None, notes=None):
    """Email the team that a customer has paid. Returns True if it was sent."""
    try:
        lines = [
            "A customer has paid for an order on the Zoiko Mobile website.",
            "",
            f"Type: {_clean(kind)}",
            f"Order reference: {_clean(order_ref)}",
            f"Total paid: {_clean(total)}",
            f"Customer email: {_clean(customer_email)}",
            "",
        ]
        if items:
            lines.append("Items:")
            lines += [f"  - {_clean(i)}" for i in items]
            lines.append("")
        lines += _address_block("Billing details", billing)
        lines += _address_block("Delivery details", shipping)
        if notes:
            lines += [_clean(n) for n in notes] + [""]
        lines.append("This is an automatic notification from the Zoiko Mobile backend.")

        from_email = getattr(settings, "DEFAULT_FROM_EMAIL", None) or "noreply@zoikomobile.co.uk"
        EmailMessage(
            subject=f"New paid order {_clean(order_ref)} - {_clean(kind)}",
            body="\n".join(lines),
            from_email=from_email,
            to=purchase_recipients(),
        ).send(fail_silently=False)
        logger.info("Purchase alert sent for %s", _clean(order_ref))
        return True
    except Exception:
        logger.exception("Could not send purchase alert for %s", order_ref)
        return False


def notify_team_of_sim_problem(order_ref, customer_email, status_label, detail, next_step):
    """Email the team that a paid order's SIM was not activated. Never raises."""
    try:
        lines = [
            "A customer has paid, but their SIM order was not completed on Transatel.",
            "",
            f"Order reference: {_clean(order_ref)}",
            f"Customer email: {_clean(customer_email)}",
            f"SIM status: {_clean(status_label)}",
            f"Details: {_clean(detail) or '-'}",
            "",
            f"What to do: {_clean(next_step)}",
            "",
            "Find the order in Django admin: Orders > Checkout payments > search the order reference.",
            "This is an automatic notification from the Zoiko Mobile backend.",
        ]
        from_email = getattr(settings, "DEFAULT_FROM_EMAIL", None) or "noreply@zoikomobile.co.uk"
        EmailMessage(
            subject=f"ACTION NEEDED: SIM not activated for {_clean(order_ref)} - {_clean(status_label)}",
            body="\n".join(lines),
            from_email=from_email,
            to=purchase_recipients(),
        ).send(fail_silently=False)
        logger.info("SIM problem alert sent for %s", _clean(order_ref))
        return True
    except Exception:
        logger.exception("Could not send SIM problem alert for %s", order_ref)
        return False


def security_recipients():
    """SECURITY_ALERT_EMAIL (comma-separated), else the Operations mailbox."""
    raw = getattr(settings, "SECURITY_ALERT_EMAIL", "") or ""
    found = [a.strip() for a in str(raw).replace(";", ",").split(",") if a.strip()]
    return found or purchase_recipients()


def _send_ops_alert(subject, lines, log_ref, recipients=None):
    """Send one Operations alert. Never raises.

    Operations alerts carry references only, never customer contact details,
    ICCID, IMSI, activation data or account details (Plan change V1.2 §04):
    staff open the record in Django admin for the rest.
    """
    try:
        from_email = getattr(settings, "DEFAULT_FROM_EMAIL", None) or "noreply@zoikomobile.co.uk"
        EmailMessage(subject=subject, body="\n".join(lines), from_email=from_email,
                     to=recipients or purchase_recipients()).send(fail_silently=False)
        return True
    except Exception:
        logger.exception("Could not send Operations alert for %s", log_ref)
        return False


def returns_recipients():
    """RETURNS_ALERT_EMAIL (comma-separated), else the Operations mailbox."""
    raw = getattr(settings, "RETURNS_ALERT_EMAIL", "") or ""
    found = [a.strip() for a in str(raw).replace(";", ",").split(",") if a.strip()]
    return found or purchase_recipients()


def notify_team_of_return_deadlines(lines, overdue=0, total=0):
    """Email the returns team about refund deadlines due soon / overdue / needing
    review (Returns Addendum v1.1 Q10). References only. Never raises."""
    prefix = "ACTION NEEDED: " if overdue else ""
    subject = f"{prefix}Returns deadlines: {total} case alert(s)" + (f", {overdue} overdue" if overdue else "")
    return _send_ops_alert(subject, [_clean(line) if line else "" for line in lines], "returns deadlines",
                           recipients=returns_recipients())


def notify_team_of_held_transfer(line_ref, code_type, operation):
    """Email the team that a waiting PAC/STAC is held because another change
    holds the line (one change per line). Never raises."""
    return _send_ops_alert(
        f"ACTION NEEDED: number transfer held on line {_clean(line_ref)}",
        [
            f"A customer's {_clean(code_type)} number transfer is ready to send, but it is being held because "
            f"another change ({_clean(operation)}) is in progress on the same line.",
            "",
            f"Line: {_clean(line_ref)}",
            "",
            "The transfer will be sent automatically once the other change has finished. "
            "Check that change is moving, because a PAC/STAC expires 30 days after the customer received it.",
            "",
            "Find it in Django admin: Add line > Port requests > search the line.",
            "This is an automatic notification from the Zoiko Mobile backend.",
        ],
        line_ref,
    )


def notify_team_of_line_conflict(order_ref, reason):
    """Email the team that a paid website checkout could not get its Line
    because of an ownership conflict. Never raises."""
    return _send_ops_alert(
        f"ACTION NEEDED: line not created for {_clean(order_ref)} (ownership conflict)",
        [
            "A paid website order's SIM could not be added to the customer's account because of an ownership "
            "conflict. The SIM was NOT moved between accounts.",
            "",
            f"Order reference: {_clean(order_ref)}",
            f"Reason: {_clean(reason)}",
            "",
            "Check who owns this SIM before doing anything.",
            "Find it in Django admin: Add line > Line events > search the order reference.",
            "This is an automatic notification from the Zoiko Mobile backend.",
        ],
        order_ref,
    )


def notify_team_of_activation_help(case_ref, order_ref, kind_label, channel):
    """Email the team that a customer asked for help on the Activate-your-SIM
    page (CTO ZMUK-ACT-001). References only. Never raises."""
    return _send_ops_alert(
        f"ACTION NEEDED: SIM set-up help requested ({_clean(case_ref)})",
        [
            "A customer asked for help on the Activate your SIM page. Nothing was activated, claimed or "
            "retried automatically.",
            "",
            f"Case: {_clean(case_ref)}",
            f"Order reference: {_clean(order_ref) or '(not given: signed-in account case)'}",
            f"Problem: {_clean(kind_label)}",
            f"Raised by: {'a guest with a verified order pass' if channel == 'guest' else 'a signed-in customer'}",
            "",
            "Check the order, SIM allocation and supplier state before contacting the customer. "
            "Do not activate an unidentified or unpaid SIM (D2).",
            "Find it in Django admin: Activation > Activation assistance cases > search the case.",
            "This is an automatic notification from the Zoiko Mobile backend.",
        ],
        case_ref,
    )


def notify_team_of_line_limit_hold(order_ref, reason):
    """Email the team that a PAID website order was held because the account
    has no free line slot (five-line limit addendum 04). Never raises."""
    return _send_ops_alert(
        f"ACTION NEEDED: paid order {_clean(order_ref)} held by the five-line limit",
        [
            "A customer paid for a website order, but their account has no free line slot left, so the SIMs "
            "were NOT sent to Transatel and no line was activated.",
            "",
            f"Order reference: {_clean(order_ref)}",
            f"Reason: {_clean(reason)}",
            "",
            "Contact the customer and agree a resolution: an approved exception (Add line > Line cap overrides), "
            "or a refund. After an approved exception, set the order's 'Sim status' back to Pending in admin; "
            "the limit is checked again before anything is activated. After a full refund, Finance starts a "
            "release (Orders > Line slot releases (refunds) > Add) and a different person in Operations "
            "completes it once Transatel shows nothing was provisioned. Leave the 'Sim status' as it is.",
            "Find the order in Django admin: Orders > Checkout payments > search the order reference.",
            "This is an automatic notification from the Zoiko Mobile backend.",
        ],
        order_ref,
    )


def notify_team_of_over_limit_account(account_id, occupied, limit):
    """Email the team that an account holds more lines than its limit
    (five-line addendum 01: flag for review, never suspend). Never raises."""
    return _send_ops_alert(
        f"REVIEW: account {_clean(account_id)} is above the line limit ({_clean(occupied)}/{_clean(limit)})",
        [
            "An account holds more mobile lines than its limit allows. Nothing has been suspended or removed, "
            "and the account can't add another line until this is resolved.",
            "",
            f"Account ID: {_clean(account_id)}",
            f"Lines (including lines being set up): {_clean(occupied)}",
            f"Limit: {_clean(limit)}",
            "",
            "Operations/Security: review how the account got here. Either approve an exception "
            "(Add line > Line cap overrides) or agree a resolution with the customer. Do not terminate "
            "an active service without that agreement.",
            "Find the lines in Django admin: Add line > Lines > filter by owner ID.",
            "This is an automatic notification from the Zoiko Mobile backend.",
        ],
        f"account {account_id}",
    )


def notify_team_of_repeated_line_limit_refusals(account_id, refusals, hours):
    """Email the team that one account was refused a new line unusually often
    (CTO V1.4 §6.2: ordinary refusals are only audited). Never raises."""
    return _send_ops_alert(
        f"REVIEW: account {_clean(account_id)} refused a new line {_clean(refusals)} times in {_clean(hours)}h",
        [
            "An account at its line limit has repeatedly tried to add more mobile lines. Each attempt was refused "
            "and nothing was bought or changed. This is sent once per period, not for every refusal.",
            "",
            f"Account ID: {_clean(account_id)}",
            f"Refusals in the last {_clean(hours)} hours: {_clean(refusals)}",
            "",
            "Operations/Security: check whether this is a customer who needs help (e.g. an exception under "
            "Add line > Line cap overrides) or unusual/automated activity.",
            "Find the attempts in Django admin: Add line > Line events > kind \"line_limit_refused\".",
            "This is an automatic notification from the Zoiko Mobile backend.",
        ],
        f"account {account_id}",
    )


def notify_team_of_slot_release_escalated(order_ref, note):
    """Email the team that a refunded order's line-slot release was escalated
    (CTO V1.4 §04: if uncertain, keep the hold and escalate). Never raises."""
    return _send_ops_alert(
        f"ACTION NEEDED: line slot release for {_clean(order_ref)} escalated",
        [
            "Finance or Operations could not confirm that a refunded website order is safe to close, so its "
            "line slots are still held and nothing was changed.",
            "",
            f"Order reference: {_clean(order_ref)}",
            f"Reason given: {_clean(note)}",
            "",
            "Review the order with Finance and Network Operations. Once the case is clear, Finance can start a "
            "new release (Orders > Line slot releases (refunds) > Add).",
            "This is an automatic notification from the Zoiko Mobile backend.",
        ],
        order_ref,
    )


def notify_team_of_stuck_lock(line_ref, operation, reference, held_hours):
    """Email the team that a line has been locked by one change for too long.
    The lock is never released automatically. Never raises."""
    return _send_ops_alert(
        f"ACTION NEEDED: line {_clean(line_ref)} locked for {held_hours} hours",
        [
            f"A {_clean(operation)} has held line {_clean(line_ref)} for {held_hours} hours. While it is held, "
            "no other change (plan change, SIM change or number transfer) can run on this line.",
            "",
            f"Line: {_clean(line_ref)}",
            f"Held by: {_clean(operation)} {_clean(reference)}",
            "",
            "Check whether that change is still moving. Finish or cancel it through its own queue; do not delete "
            "the lock by hand, because the change may already have been made with the network.",
            "Find it in Django admin: Sim change > Line operation locks.",
            "This is an automatic notification from the Zoiko Mobile backend.",
        ],
        line_ref,
    )


def notify_team_of_security_incident(incident_ref, line_ref, headline, details=()):
    """Email the team about a lost / stolen SIM incident that needs action
    (bar to carry out, bar outcome unknown, in-flight change to reconcile…).
    References only, no customer details. Never raises."""
    return _send_ops_alert(
        f"URGENT: {_clean(headline)} ({_clean(incident_ref)})",
        [
            f"{_clean(headline)}.",
            "",
            f"Incident: {_clean(incident_ref)}",
            f"Line: {_clean(line_ref)}",
            *[_clean(d) for d in details],
            "",
            "A lost or stolen SIM bar takes priority over every other change on the line. Do not lift a bar "
            "or resend a supplier action without the incident's own two-person steps.",
            "Find it in Django admin: Sim change > Line security incidents.",
            "This is an automatic notification from the Zoiko Mobile backend.",
        ],
        incident_ref,
    )


def notify_security_of_unusual_session(incident_ref, line_ref, signals=()):
    """Email Security that a self-service lost / stolen report came from an
    unusual session (CT-004 handoff §03). The report itself goes ahead; this
    asks Security to review who made it. References only. Never raises."""
    return _send_ops_alert(
        f"SECURITY REVIEW: unusual session on a lost / stolen report ({_clean(incident_ref)})",
        [
            "A lost or stolen SIM report was made from a session that needs a Security review.",
            "The report was accepted and the emergency bar is going ahead as normal; do not delay it.",
            "",
            f"Incident: {_clean(incident_ref)}",
            f"Line: {_clean(line_ref)}",
            "Signals:",
            *[f"- {_clean(s)}" for s in signals],
            "",
            "Check whether the account holder made this report. Consider signing the account out of all devices.",
            "Find it in Django admin: Sim change > Line security incidents.",
            "This is an automatic notification from the Zoiko Mobile backend.",
        ],
        incident_ref,
        recipients=security_recipients(),
    )


def notify_security_of_new_sim_state(incident_ref, line_ref, state, supplier_status, read_ref):
    """Email Security and Operations that after a lost / stolen SIM swap the
    replacement SIM is NOT barred (or couldn't be read) (CT-004 G10).
    References only. Never raises."""
    recipients = list(dict.fromkeys(security_recipients() + purchase_recipients()))
    headline = ("the replacement SIM is ACTIVE" if state == "active"
                else "the replacement SIM's state could not be read")
    return _send_ops_alert(
        f"SECURITY CHECK NOW: after a lost / stolen swap {headline} ({_clean(incident_ref)})",
        [
            f"After the SIM swap on a lost / stolen line, {headline}.",
            "We expected the bar to carry over to the new SIM. If the new SIM is working, service is live "
            "without the three-person restore.",
            "",
            f"Incident: {_clean(incident_ref)}",
            f"Line: {_clean(line_ref)}",
            f"Supplier status of the new SIM: {_clean(supplier_status) or 'unknown'}",
            f"Supplier read: {_clean(read_ref)}",
            "",
            "Check the new SIM in Auriga now. Unless the account holder is verified and the account recovered, "
            "ask Network Ops to bar it, and record what was done on the incident.",
            "Find it in Django admin: Sim change > Line security incidents.",
            "This is an automatic notification from the Zoiko Mobile backend.",
        ],
        incident_ref,
        recipients=recipients,
    )


def notify_ops_of_held_recharge(order_ref, reasons=()):
    """Email Operations and Security that a paid recharge was held because the
    SIM is on a security hold (lost / stolen, or replaced). Nothing was sent
    to Transatel. References only. Never raises."""
    recipients = list(dict.fromkeys(purchase_recipients() + security_recipients()))
    return _send_ops_alert(
        f"ACTION NEEDED: paid recharge held for a security hold ({_clean(order_ref)})",
        [
            "A recharge was paid for a SIM that is on a security hold, so the SIM was NOT reactivated.",
            "Nothing was sent to Transatel and nothing was refunded.",
            "",
            f"Recharge order: {_clean(order_ref)}",
            "Reasons:",
            *[f"- {_clean(r)}" for r in reasons],
            "",
            "Decide what happens to the payment (for example a refund in Stripe), then record it on the order.",
            "Do not reactivate the SIM while the lost / stolen incident is open.",
            "Find it in Django admin: Recharge > Recharge orders (status: On hold - security).",
            "This is an automatic notification from the Zoiko Mobile backend.",
        ],
        order_ref,
        recipients=recipients,
    )
