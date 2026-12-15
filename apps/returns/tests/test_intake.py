"""Email / phone notices (Addendum v1.1 Q8)."""

from datetime import timedelta

from django.test import TestCase
from django.utils import timezone

from apps.returns.models import ReturnCase, ReturnIntake
from apps.returns.services import cases, intake
from apps.returns.tests.helpers import device_order, staff

V = ReturnIntake.Verification


class IntakeTests(TestCase):

    def setUp(self):
        self.agent = staff("agent", "Returns: Customer care")
        self.supervisor = staff("sup", "Returns: Customer care supervisor")
        self.payment, self.items, _ = device_order()
        self.received = timezone.now() - timedelta(days=2)

    def record(self):
        return intake.record_intake(actor=self.agent, received_at=self.received, channel="email",
                                    notice_kind="cancellation", customer_words="I want to cancel my order.",
                                    claimed_order_ref=self.payment.order_ref, contact_email="buyer@example.com")

    def test_notice_kept_at_original_time_and_immutable(self):
        notice = self.record()
        self.assertTrue(notice.reference.startswith("RIN-"))
        self.assertEqual(notice.received_at, self.received)
        ack = intake.acknowledgment_text(notice)
        self.assertNotIn(self.payment.order_ref, ack)
        self.assertNotIn("Phone", ack)
        notice.customer_words = "changed"
        with self.assertRaises(ValueError):
            notice.save(update_fields=["customer_words"])

    def test_assisted_verification_needs_more_than_postcode_ref_last4_and_a_supervisor(self):
        notice = self.record()
        with self.assertRaises(cases.CaseRefused) as ctx:
            intake.verify_intake(notice, actor=self.agent, method=V.ASSISTED, payment=self.payment,
                                 evidence="Checked", evidence_facts=["postcode", "order_reference", "card_last4"],
                                 reason_code="INBOX_INACCESSIBLE", supervisor=self.supervisor)
        self.assertEqual(ctx.exception.code, "LOW_ASSURANCE")
        with self.assertRaises(cases.CaseRefused) as ctx:
            intake.verify_intake(notice, actor=self.agent, method=V.ASSISTED, payment=self.payment,
                                 evidence="Checked", evidence_facts=["delivery_photo_id_match"],
                                 reason_code="INBOX_INACCESSIBLE", supervisor=self.agent)
        self.assertEqual(ctx.exception.code, "SUPERVISOR_REQUIRED")
        verified = intake.verify_intake(notice, actor=self.agent, method=V.ASSISTED, payment=self.payment,
                                        evidence="Photo ID matched delivery name; call-back to order phone",
                                        evidence_facts=["photo_id", "callback_order_phone"],
                                        reason_code="INBOX_INACCESSIBLE", supervisor=self.supervisor)
        self.assertEqual(verified.verification, V.ASSISTED)

    def test_case_from_notice_keeps_the_notice_time(self):
        notice = self.record()
        with self.assertRaises(cases.CaseRefused) as ctx:
            cases.create_case(self.payment, items=[(self.items[0], 1)], reason="change_of_mind",
                              channel=ReturnCase.Channel.ASSISTED, intake=notice)
        self.assertEqual(ctx.exception.code, "INTAKE_NOT_VERIFIED")
        notice = intake.verify_intake(notice, actor=self.agent, method=V.ORDER_EMAIL_LINK, payment=self.payment)
        case = cases.create_case(self.payment, items=[(self.items[0], 1)], reason="change_of_mind",
                                 channel=ReturnCase.Channel.ASSISTED, intake=notice, actor=self.agent)
        self.assertEqual(case.notice_received_at, self.received)  # not the verification time

    def test_needs_permission_and_words(self):
        with self.assertRaises(cases.CaseRefused):
            intake.record_intake(actor=self.supervisor, received_at=self.received, channel="phone",
                                 notice_kind="fault", customer_words="Broken")
        with self.assertRaises(cases.CaseRefused):
            intake.record_intake(actor=self.agent, received_at=self.received, channel="phone",
                                 notice_kind="fault", customer_words=" ")
