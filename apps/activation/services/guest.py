"""Guest order verification (CTO ZMUK-ACT-001 D4, section 04).

start  — order reference + purchase email. The reply is always the same; a
         code is emailed only when both match a PAID website order (and the
         journey is open for that order). The email is sent off the request,
         so neither the reply nor its timing reveals a match (A04).
verify — the code is checked and used up in one locked step, then a 15-minute
         read-only pass for that one order is issued.

An email code proves temporary control of an inbox, nothing more: the pass
never gives line ownership or account access (section 02).
"""

import logging
import re

from apps.orders.models import CheckoutPayment
from apps.orders.sim_fulfilment import sim_plan_lines

from .. import utils
from . import background, grants
from .security import feature_open

logger = logging.getLogger("apps.activation")

ORDER_REF_RE = re.compile(r"^CHK-[0-9A-F]{10}$")

START_MESSAGE = (
    "If these details match a paid order, we've emailed a 6-digit code to the purchase email address. "
    "It expires in 10 minutes."
)


def normalise_order_ref(value: str) -> str:
    return (value or "").strip().upper()


def _purchase_emails(payment: CheckoutPayment) -> set[str]:
    billing = ((payment.payload or {}).get("billingAddress") or {}) if isinstance(payment.payload, dict) else {}
    found = {utils.normalise_email(payment.email)}
    if isinstance(billing, dict):
        found.add(utils.normalise_email(billing.get("email") or ""))
    found.discard("")
    return found


def matching_paid_order(order_ref: str, email: str) -> CheckoutPayment | None:
    """The paid website order with this reference and purchase email, or None."""
    if not ORDER_REF_RE.match(order_ref or ""):
        return None
    payment = CheckoutPayment.objects.filter(order_ref=order_ref, status=CheckoutPayment.STATUS_PAID).first()
    if payment is None or email not in _purchase_emails(payment):
        return None
    if not sim_plan_lines(payment.payload):
        return None  # nothing to set up: no SIM in this order
    return payment


def _send_code(email: str, order_ref: str) -> None:
    try:
        utils.create_and_send_otp(email, purpose=utils.OTP_PURPOSE_GUEST, order_ref=order_ref)
    except utils.OtpSendError:
        pass  # already logged (no address, code or raw error); the customer can ask again


def start(order_ref: str, email: str) -> None:
    """Send a code if, and only if, the details match. Returns nothing on purpose."""
    order_ref = normalise_order_ref(order_ref)
    email = utils.normalise_email(email)
    payment = matching_paid_order(order_ref, email)
    if payment is None or not feature_open(order_ref=order_ref):
        logger.info("Activation guest start: no code sent")
        return
    if not utils.can_resend(email, purpose=utils.OTP_PURPOSE_GUEST):
        logger.info("Activation guest start: no code sent (per-email limit)")
        return
    background.run(_send_code, email, order_ref)


def verify(order_ref: str, email: str, code: str, request):
    """Use the code up and issue the pass. Returns (grant, secret) or None."""
    order_ref = normalise_order_ref(order_ref)
    email = utils.normalise_email(email)
    if not ORDER_REF_RE.match(order_ref):
        utils._burn_hash_check(code)
        return None
    if not utils.verify_and_consume_order_otp(email, order_ref, code):
        return None
    # Re-check at the moment of issue: still paid, still matching, still open.
    if matching_paid_order(order_ref, email) is None or not feature_open(order_ref=order_ref):
        return None
    return grants.issue(order_ref, request)
