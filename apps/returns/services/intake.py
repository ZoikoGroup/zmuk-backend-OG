"""Cancellation / fault notices received by email, phone or post (Addendum v1.1 Q8).

* `record_intake` — immediately, at the time the notice was received: the
  original date, channel, the customer's own words and the agent. The
  acknowledgment sent back must not expose order details (`acknowledgment_text`).
  The notice timestamp is never moved to the later verification date.
* `verify_intake` — before any order data is disclosed or a case changed:
    - ORDER_EMAIL_LINK: the person redeemed a link sent to the order's own
      email (Phase 1 guest-link flow passes this in);
    - ASSISTED: supervised, evidence-based verification under the Support
      policy — needs a reason code, the evidence checked, and a DIFFERENT
      supervisor. Postcode, order reference and last four card digits alone
      are not accepted as a high-assurance check.
* `mark_unverifiable` — the notice stays on record (and keeps its time).
"""

from __future__ import annotations

from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from apps.orders.models import CheckoutPayment

from ..models import ReturnIntake
from .cases import CaseRefused, _require

RECORD_PERM = "returns.record_return_intake"
VERIFY_PERM = "returns.verify_return_intake"
SUPERVISE_PERM = "returns.supervise_return_intake"

V = ReturnIntake.Verification

# Facts that are NOT enough on their own for assisted verification (Q8).
LOW_ASSURANCE = {"postcode", "order_reference", "card_last4"}
ASSISTED_REASON_CODES = {
    "INBOX_INACCESSIBLE": "Customer can't access the order email inbox",
    "EMAIL_DISPUTED": "The order email is disputed",
    "VULNERABLE_CUSTOMER": "Vulnerable customer — supported verification",
    "THIRD_PARTY_AUTHORISED": "Authorised third party acting for the customer",
}


def acknowledgment_text(intake: ReturnIntake) -> str:
    """What may be sent back straight away: no order details, items or amounts."""
    return (f"We received your message on {timezone.localtime(intake.received_at):%d %B %Y at %H:%M} "
            f"(our reference {intake.reference}). We will verify the order with you before discussing "
            "any details. The date and time above are kept as the date of your notice.")


def record_intake(*, actor, received_at, channel: str, notice_kind: str, customer_words: str,
                  source_message_ref: str = "", claimed_order_ref: str = "", contact_email: str = "",
                  contact_phone: str = "") -> ReturnIntake:
    _require(actor, RECORD_PERM)
    if channel not in ReturnIntake.Channel.values or notice_kind not in ReturnIntake.NoticeKind.values:
        raise CaseRefused("BAD_INPUT", "Unknown channel or notice kind.")
    if not (customer_words or "").strip():
        raise CaseRefused("WORDS_REQUIRED", "Record the customer's own words.")
    if received_at is None or received_at > timezone.now() + timedelta(minutes=5):
        raise CaseRefused("BAD_TIME", "The time received is missing or in the future.")
    return ReturnIntake.objects.create(
        received_at=received_at, channel=channel, notice_kind=notice_kind, customer_words=customer_words,
        source_message_ref=source_message_ref[:200], claimed_order_ref=claimed_order_ref.strip()[:40],
        contact_email=contact_email.strip(), contact_phone=contact_phone.strip()[:40], agent=actor,
    )


def verify_intake(intake: ReturnIntake, *, actor, method: str, payment: CheckoutPayment,
                  evidence: str = "", evidence_facts=(), reason_code: str = "", supervisor=None) -> ReturnIntake:
    _require(actor, VERIFY_PERM)
    with transaction.atomic():
        locked = ReturnIntake.objects.select_for_update().get(pk=intake.pk)
        if locked.verification in (V.ORDER_EMAIL_LINK, V.ASSISTED):
            raise CaseRefused("ALREADY_VERIFIED", "This notice is already verified.")
        if method == V.ORDER_EMAIL_LINK:
            reason_code = reason_code or "ORDER_EMAIL_LINK"
        elif method == V.ASSISTED:
            if reason_code not in ASSISTED_REASON_CODES:
                raise CaseRefused("REASON_CODE", "Choose a reason code for assisted verification.")
            facts = {str(f).strip().lower() for f in evidence_facts if str(f).strip()}
            if not facts or facts <= LOW_ASSURANCE:
                raise CaseRefused("LOW_ASSURANCE",
                                  "Postcode, order reference and last four card digits alone are not enough.")
            if not (evidence or "").strip():
                raise CaseRefused("EVIDENCE_REQUIRED", "Describe the evidence checked.")
            if supervisor is None or supervisor.pk == actor.pk:
                raise CaseRefused("SUPERVISOR_REQUIRED", "A different supervisor must approve assisted verification.")
            _require(supervisor, SUPERVISE_PERM)
        else:
            raise CaseRefused("BAD_INPUT", "Unknown verification method.")
        locked.verification, locked.verification_reason_code = method, reason_code[:40]
        locked.verification_evidence = (evidence or "").strip()
        if evidence_facts:
            locked.verification_evidence += f"\nFacts checked: {', '.join(sorted(map(str, evidence_facts)))}"
        locked.verified_by, locked.supervised_by = actor, supervisor
        locked.verified_at, locked.payment = timezone.now(), payment
        locked.save(update_fields=["verification", "verification_reason_code", "verification_evidence",
                                   "verified_by", "supervised_by", "verified_at", "payment"])
    return locked


def propose_assisted(intake: ReturnIntake, *, actor, payment: CheckoutPayment, evidence: str,
                     evidence_facts, reason_code: str) -> ReturnIntake:
    """Step 1 of assisted verification: the agent records what they checked.
    Nothing is disclosed or unlocked until a different supervisor approves."""
    _require(actor, VERIFY_PERM)
    if reason_code not in ASSISTED_REASON_CODES:
        raise CaseRefused("REASON_CODE", "Choose a reason code for assisted verification.")
    facts = sorted({str(f).strip().lower() for f in (evidence_facts or ()) if str(f).strip()})
    if not facts or set(facts) <= LOW_ASSURANCE:
        raise CaseRefused("LOW_ASSURANCE", "Postcode, order reference and last four card digits alone are not enough.")
    if not (evidence or "").strip():
        raise CaseRefused("EVIDENCE_REQUIRED", "Describe the evidence checked.")
    with transaction.atomic():
        locked = ReturnIntake.objects.select_for_update().get(pk=intake.pk)
        if locked.verification != V.UNVERIFIED:
            raise CaseRefused("NOT_UNVERIFIED", "This notice is not awaiting verification.")
        locked.proposal = {"payment_id": payment.pk, "evidence": evidence.strip(), "facts": facts,
                           "reason_code": reason_code}
        locked.proposed_by, locked.proposed_at = actor, timezone.now()
        locked.save(update_fields=["proposal", "proposed_by", "proposed_at"])
    return locked


def decide_assisted(intake: ReturnIntake, *, supervisor, approve: bool, note: str = "") -> ReturnIntake:
    """Step 2: a different supervisor approves (→ verified) or declines (proposal cleared)."""
    _require(supervisor, SUPERVISE_PERM)
    with transaction.atomic():
        locked = ReturnIntake.objects.select_for_update().get(pk=intake.pk)
        if (locked.verification != V.UNVERIFIED or not locked.proposal or locked.proposed_by_id is None
                or locked.proposal.get("status") == "declined"):
            raise CaseRefused("NO_PROPOSAL", "There is no assisted verification awaiting approval.")
        if locked.proposed_by_id == supervisor.pk:
            raise CaseRefused("SUPERVISOR_REQUIRED", "A different supervisor must approve assisted verification.")
        if not approve:
            if not (note or "").strip():
                raise CaseRefused("NOTE_REQUIRED", "Say why the verification was declined.")
            locked.proposal = {**locked.proposal, "declined_by": supervisor.pk, "declined_note": note.strip(),
                               "declined_at": timezone.now().isoformat(), "status": "declined"}
            locked.save(update_fields=["proposal"])
            return locked
        proposal = dict(locked.proposal)
    payment = CheckoutPayment.objects.get(pk=proposal["payment_id"])
    return verify_intake(locked, actor=locked.proposed_by, method=V.ASSISTED, payment=payment,
                         evidence=proposal["evidence"], evidence_facts=proposal["facts"],
                         reason_code=proposal["reason_code"], supervisor=supervisor)


def mark_unverifiable(intake: ReturnIntake, *, actor, evidence: str) -> ReturnIntake:
    _require(actor, VERIFY_PERM)
    with transaction.atomic():
        locked = ReturnIntake.objects.select_for_update().get(pk=intake.pk)
        if locked.verification != V.UNVERIFIED:
            raise CaseRefused("NOT_UNVERIFIED", "Only an unverified notice can be marked unverifiable.")
        locked.verification, locked.verification_evidence = V.FAILED, (evidence or "").strip()
        locked.verified_by, locked.verified_at = actor, timezone.now()
        locked.save(update_fields=["verification", "verification_evidence", "verified_by", "verified_at"])
    return locked
