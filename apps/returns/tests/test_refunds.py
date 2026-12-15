"""Refund allocation, maker/checker and Stripe refund recording
(Addendum v1.1 Q7, Q11, Q13; acceptance tests 01, 06, 07)."""

from unittest import mock

from django.test import TestCase, override_settings

from apps.orders import payment_verification as pv
from apps.orders.models import CheckoutPayment
from apps.returns.models import RefundAllocation, ReturnCase, StripeRefund
from apps.returns.services import cases, refunds
from apps.returns.tests.helpers import device_order, staff

A, F, EN = RefundAllocation.Status, ReturnCase.Financial, ReturnCase.Entitlement


def stripe_refund(payment, amount, status="succeeded", refund_id="re_1", currency="gbp", intent=None):
    return {"id": refund_id, "object": "refund", "amount": amount, "currency": currency, "status": status,
            "payment_intent": intent or payment.stripe_payment_intent_id, "charge": "ch_1", "created": 1765000000}


@override_settings(RETURNS_REFUND_RECORDING_ENABLED=True)
class RefundTests(TestCase):

    def setUp(self):
        self.assessor = staff("assessor", "Returns: Operations assessor")
        self.maker = staff("maker", "Returns: Finance maker")
        self.checker = staff("checker", "Returns: Finance checker")
        # 2 phones at £199 with a £20 coupon → paid 37800
        self.payment, self.items, _ = device_order(quantity=2, coupon_pence=2000)
        self.item = self.items[0]
        self.case = cases.create_case(self.payment, items=[(self.item, 1)], reason=ReturnCase.Reason.FAULTY,
                                      channel=ReturnCase.Channel.PORTAL_GUEST)
        cases.decide_entitlement(self.case, actor=self.assessor, decision=EN.UPHELD, remedy="refund")
        self.case.refresh_from_db()
        self.stripe = {}
        patcher = mock.patch("apps.orders.payment_verification.retrieve_refund",
                             side_effect=lambda rid: dict(self.stripe[rid]))
        patcher.start()
        self.addCleanup(patcher.stop)

    def propose(self, amount, actor=None, case=None):
        case = case or self.case
        ri = case.items.get()
        return refunds.propose_allocation(case, actor=actor or self.maker,
                                          lines=[(ri, ri.order_item, amount, RefundAllocation.Kind.ITEM)],
                                          basis="Pro rata of amount paid")[0]

    def test_suggested_amount_is_what_was_actually_paid(self):
        self.assertEqual(self.item.paid_pence, 37800)
        self.assertEqual(refunds.suggested_item_amount(self.case.items.get()), 18900)

    def test_three_different_people(self):
        with self.assertRaises(cases.CaseRefused):
            self.propose(18900, actor=self.checker)  # no maker permission
        alloc = self.propose(18900)
        with self.assertRaises(cases.CaseRefused):
            refunds.approve_allocation(alloc, actor=self.maker)  # maker can't check
        both = staff("both", "Returns: Finance maker", "Returns: Finance checker")
        own = refunds.propose_allocation(self.case, actor=both, lines=[
            (self.case.items.get(), self.item, 100, RefundAllocation.Kind.ITEM)], basis="x")[0]
        with self.assertRaises(cases.CaseRefused) as ctx:
            refunds.approve_allocation(own, actor=both)
        self.assertEqual(ctx.exception.code, "SAME_PERSON")
        refunds.approve_allocation(alloc, actor=self.checker)
        self.case.refresh_from_db()
        self.assertEqual(self.case.financial_status, F.APPROVED)

    def test_item_cap_is_cumulative_across_cases(self):
        self.propose(18900)
        second = cases.create_case(self.payment, items=[(self.item, 1)], reason=ReturnCase.Reason.FAULTY,
                                   channel=ReturnCase.Channel.PORTAL_GUEST)
        cases.decide_entitlement(second, actor=self.assessor, decision=EN.UPHELD)
        second.refresh_from_db()
        self.propose(18900, case=second)
        with self.assertRaises(cases.CaseRefused) as ctx:
            self.propose(1, case=second)
        self.assertEqual(ctx.exception.code, "OVER_CAP")

    def test_delivery_only_when_whole_order_returned(self):
        with self.assertRaises(cases.CaseRefused) as ctx:
            refunds.propose_allocation(self.case, actor=self.maker, basis="x", lines=[
                (None, self.item, 1, RefundAllocation.Kind.DELIVERY)])
        self.assertEqual(ctx.exception.code, "NOT_WHOLE_ORDER")

    def test_needs_upheld_decision(self):
        case = cases.create_case(self.payment, items=[(self.item, 1)], reason=ReturnCase.Reason.FAULTY,
                                 channel=ReturnCase.Channel.PORTAL_GUEST)
        with self.assertRaises(cases.CaseRefused) as ctx:
            self.propose(100, case=case)
        self.assertEqual(ctx.exception.code, "NOT_UPHELD")

    def approved(self, amount=18900):
        alloc = self.propose(amount)
        return refunds.approve_allocation(alloc, actor=self.checker)

    def test_record_refund_pinned_to_order_payment(self):
        alloc = self.approved()
        self.stripe["re_other"] = stripe_refund(self.payment, 18900, refund_id="re_other", intent="pi_someone_else")
        with self.assertRaises(cases.CaseRefused) as ctx:
            refunds.record_stripe_refund(self.case, actor=self.maker, refund_id="re_other", allocations=[alloc])
        self.assertEqual(ctx.exception.code, "REFUND_MISMATCH")
        self.stripe["re_wrong"] = stripe_refund(self.payment, 18000, refund_id="re_wrong")
        with self.assertRaises(cases.CaseRefused):
            refunds.record_stripe_refund(self.case, actor=self.maker, refund_id="re_wrong", allocations=[alloc])
        self.assertFalse(StripeRefund.objects.exists())

    def test_pending_then_succeeded_via_webhook_state(self):
        alloc = self.approved()
        self.stripe["re_1"] = stripe_refund(self.payment, 18900, status="pending")
        refunds.record_stripe_refund(self.case, actor=self.maker, refund_id="re_1", allocations=[alloc])
        self.case.refresh_from_db()
        self.assertEqual(self.case.financial_status, F.PENDING)
        refunds.apply_stripe_refund(stripe_refund(self.payment, 18900, status="succeeded"), event_id="evt_2")
        refunds.apply_stripe_refund(stripe_refund(self.payment, 18900, status="succeeded"), event_id="evt_2")
        self.case.refresh_from_db()
        self.assertEqual(self.case.financial_status, F.SUCCEEDED)
        self.assertEqual(StripeRefund.objects.count(), 1)
        self.assertEqual(RefundAllocation.objects.get(pk=alloc.pk).status, A.SUCCEEDED)

    def test_failed_refund_is_tracked_separately(self):
        alloc = self.approved()
        self.stripe["re_1"] = stripe_refund(self.payment, 18900, status="failed")
        refunds.record_stripe_refund(self.case, actor=self.maker, refund_id="re_1", allocations=[alloc])
        self.case.refresh_from_db()
        self.assertEqual(self.case.financial_status, F.FAILED)

    def test_order_cap_includes_refunds_made_elsewhere(self):
        refunds.apply_stripe_refund(stripe_refund(self.payment, 37000, refund_id="re_elsewhere"))
        alloc = self.approved(18900)
        self.stripe["re_1"] = stripe_refund(self.payment, 18900)
        with self.assertRaises(cases.CaseRefused) as ctx:
            refunds.record_stripe_refund(self.case, actor=self.maker, refund_id="re_1", allocations=[alloc])
        self.assertIn("exceed", ctx.exception.message)

    def test_assessor_cannot_be_maker_or_recorder(self):
        both = staff("both2", "Returns: Operations assessor", "Returns: Finance maker")
        case = cases.create_case(self.payment, items=[(self.item, 1)], reason=ReturnCase.Reason.FAULTY,
                                 channel=ReturnCase.Channel.PORTAL_GUEST)
        cases.decide_entitlement(case, actor=both, decision=EN.UPHELD)
        case.refresh_from_db()
        with self.assertRaises(cases.CaseRefused) as ctx:
            self.propose(100, actor=both, case=case)
        self.assertEqual(ctx.exception.code, "SAME_PERSON")

    @override_settings(RETURNS_REFUND_RECORDING_ENABLED=False)
    def test_flag_off_points_to_manual_process(self):
        with self.assertRaises(cases.CaseRefused) as ctx:
            self.propose(100)
        self.assertEqual(ctx.exception.code, "REFUND_RECORDING_OFF")

    def test_stripe_unavailable_records_nothing(self):
        alloc = self.approved()
        with mock.patch("apps.orders.payment_verification.retrieve_refund",
                        side_effect=pv.StripeUnavailable("APIConnectionError")):
            with self.assertRaises(pv.StripeUnavailable):
                refunds.record_stripe_refund(self.case, actor=self.maker, refund_id="re_1", allocations=[alloc])
        self.assertEqual(RefundAllocation.objects.get(pk=alloc.pk).status, A.APPROVED)


@override_settings(RETURNS_REFUND_RECORDING_ENABLED=True, STRIPE_CHECKOUT_WEBHOOK_SECRET="whsec_test",
                   STRIPE_SECRET_KEY="sk_test_dummy")
class WebhookTests(TestCase):
    URL = "/api/v1/checkout/webhook/"

    def setUp(self):
        self.payment, self.items, _ = device_order()
        self.stripe = {}
        patcher = mock.patch("apps.orders.payment_verification.retrieve_refund",
                             side_effect=lambda rid: dict(self.stripe[rid]))
        patcher.start()
        self.addCleanup(patcher.stop)

    def send(self, event):
        with mock.patch("apps.orders.views.stripe.Webhook.construct_event", return_value=event):
            return self.client.post(self.URL, data=b"{}", content_type="application/json",
                                    HTTP_STRIPE_SIGNATURE="t=1,v1=x")

    def test_refund_event_uses_stripe_retrieved_state_and_dedupes(self):
        # The event body claims succeeded; Stripe (retrieved) says pending — Stripe wins.
        self.stripe["re_1"] = stripe_refund(self.payment, 19900, status="pending")
        event = {"id": "evt_r1", "type": "refund.updated",
                 "data": {"object": {"id": "re_1", "status": "succeeded"}}}
        self.assertEqual(self.send(event).status_code, 200)
        self.assertEqual(StripeRefund.objects.get().status, "pending")
        self.stripe["re_1"]["status"] = "succeeded"
        dup = self.send(event)
        self.assertTrue(dup.json().get("duplicate"))
        self.assertEqual(StripeRefund.objects.get().status, "pending")  # replay did nothing
        self.send({**event, "id": "evt_r2"})
        self.assertEqual(StripeRefund.objects.get().status, "succeeded")

    def test_charge_refunded_alone_never_marks_anything_refunded(self):
        event = {"id": "evt_c1", "type": "charge.refunded",
                 "data": {"object": {"id": "ch_1", "payment_intent": self.payment.stripe_payment_intent_id,
                                     "amount_refunded": 19900, "refunded": True}}}
        self.assertEqual(self.send(event).status_code, 200)
        self.assertFalse(StripeRefund.objects.exists())

    def test_stripe_unavailable_asks_stripe_to_retry(self):
        with mock.patch("apps.orders.payment_verification.retrieve_refund",
                        side_effect=pv.StripeUnavailable("down")):
            res = self.send({"id": "evt_r9", "type": "refund.created", "data": {"object": {"id": "re_9"}}})
        self.assertEqual(res.status_code, 503)

    @override_settings(RETURNS_REFUND_RECORDING_ENABLED=False)
    def test_flag_off_ignores_refund_events(self):
        self.stripe["re_1"] = stripe_refund(self.payment, 19900)
        res = self.send({"id": "evt_r3", "type": "refund.created", "data": {"object": {"id": "re_1"}}})
        self.assertEqual(res.status_code, 200)
        self.assertFalse(StripeRefund.objects.exists())

    def test_payment_events_are_unaffected(self):
        CheckoutPayment.objects.filter(pk=self.payment.pk).update(status=CheckoutPayment.STATUS_PENDING)
        res = self.send({"id": "evt_p1", "type": "payment_intent.payment_failed",
                         "data": {"object": {"id": self.payment.stripe_payment_intent_id,
                                             "metadata": {"order_ref": self.payment.order_ref}}}})
        self.assertEqual(res.status_code, 200)
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, CheckoutPayment.STATUS_FAILED)
