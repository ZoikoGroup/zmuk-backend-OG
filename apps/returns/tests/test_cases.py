"""Return cases: creation, quantity guard, lifecycle, review, logistics (v1.0 §04, Addendum Q9)."""

from django.test import TestCase

from apps.add_line.models import Line
from apps.inventory.models import StockPosition
from apps.orders.models import CheckoutPayment
from apps.returns.models import ReturnCase, ReturnEvent
from apps.returns.services import cases
from apps.returns.tests.helpers import delivered, device_order, staff

S, L, EN = ReturnCase.Status, ReturnCase.Logistics, ReturnCase.Entitlement


class CaseTests(TestCase):

    def setUp(self):
        self.assessor = staff("assessor", "Returns: Operations assessor", "Inventory: Operations")
        self.assessor2 = staff("assessor2", "Returns: Operations assessor")
        self.fulfil = staff("fulfil", "Fulfilment: Delivery evidence")
        self.payment, self.items, self.variant = device_order(quantity=2, with_plan=True)
        self.device, self.plan = self.items

    def open(self, qty=1, **kw):
        return cases.create_case(self.payment, items=[(self.device, qty)],
                                 reason=kw.pop("reason", ReturnCase.Reason.FAULTY),
                                 channel=ReturnCase.Channel.PORTAL_GUEST, **kw)

    def test_server_reference_and_created_event(self):
        case = self.open()
        self.assertRegex(case.reference, r"^RET-[A-Z2-9]{12}$")
        self.assertEqual(case.status, S.REQUESTED)
        self.assertEqual(ReturnEvent.objects.get(case=case).kind, "created")

    def test_cannot_return_more_than_bought_across_cases(self):
        self.open(qty=1)
        self.open(qty=1)
        with self.assertRaises(cases.CaseRefused) as ctx:
            self.open(qty=1)
        self.assertEqual(ctx.exception.code, "OVER_RETURN")

    def test_not_upheld_or_withdrawn_cases_free_their_units(self):
        first = self.open(qty=2)
        cases.withdraw(first, reason="Changed my mind about returning")
        self.open(qty=2)  # allowed again

    def test_idempotency_key_returns_same_case(self):
        a = self.open(idempotency_key="abc")
        b = self.open(idempotency_key="abc")
        self.assertEqual(a.pk, b.pk)
        self.assertEqual(ReturnCase.objects.count(), 1)

    def test_sim_plan_lines_are_never_handled_here(self):
        """Acceptance test 86: a device return never touches SIM/plan lines or the line cap."""
        with self.assertRaises(cases.CaseRefused) as ctx:
            cases.create_case(self.payment, items=[(self.plan, 1)], reason=ReturnCase.Reason.FAULTY,
                              channel=ReturnCase.Channel.PORTAL_GUEST)
        self.assertEqual(ctx.exception.code, "NOT_A_DEVICE")
        lines_before = Line.objects.count()
        case = self.open()
        cases.decide_entitlement(case, actor=self.assessor, decision=EN.NOT_UPHELD, ground="NO_FAULT_FOUND",
                                 explanation="Tested for 48h, no fault.")
        cases.transition(case, S.REVIEW, actor=self.assessor)
        cases.transition(case, S.CLOSED_NOT_UPHELD, actor=self.assessor)
        self.assertEqual(Line.objects.count(), lines_before)
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, CheckoutPayment.STATUS_PAID)
        self.assertEqual(self.payment.sim_status, "")

    def test_unpaid_order_refused(self):
        CheckoutPayment.objects.filter(pk=self.payment.pk).update(status=CheckoutPayment.STATUS_PENDING)
        self.payment.refresh_from_db()
        with self.assertRaises(cases.CaseRefused):
            self.open()

    def test_no_automatic_refusal_and_ground_required(self):
        case = self.open()
        cases.transition(case, S.REVIEW, actor=self.assessor)
        with self.assertRaises(cases.CaseRefused):
            cases.transition(case, S.CLOSED_NOT_UPHELD, actor=None)  # no decision, no human
        with self.assertRaises(cases.CaseRefused):
            cases.decide_entitlement(case, actor=self.assessor, decision=EN.NOT_UPHELD)  # no ground
        cases.decide_entitlement(case, actor=self.assessor, decision=EN.NOT_UPHELD, ground="OUTSIDE_PERIOD",
                                 explanation="Received 40 days after delivery; we can offer a repair instead.")
        with self.assertRaises(cases.CaseRefused):
            cases.transition(case, S.CLOSED_NOT_UPHELD, actor=self.fulfil)  # not an assessor
        case = cases.transition(case, S.CLOSED_NOT_UPHELD, actor=self.assessor)
        self.assertIsNotNone(case.closed_at)
        self.assertNotIn("rejected", [s for s, _ in S.choices])

    def test_internal_review_goes_to_a_different_assessor(self):
        case = self.open()
        cases.decide_entitlement(case, actor=self.assessor, decision=EN.NOT_UPHELD, ground="NO_FAULT_FOUND",
                                 explanation="No fault found.")
        cases.transition(case, S.REVIEW, actor=self.assessor)
        case = cases.transition(case, S.CLOSED_NOT_UPHELD, actor=self.assessor)
        with self.assertRaises(cases.CaseRefused):
            cases.transition(case, S.REVIEW, actor=self.assessor)  # must use request_review
        case = cases.request_review(case, reason="Customer disagrees")
        self.assertEqual((case.status, case.entitlement, case.review_count), (S.REVIEW, EN.PENDING, 1))
        with self.assertRaises(cases.CaseRefused) as ctx:
            cases.decide_entitlement(case, actor=self.assessor, decision=EN.UPHELD)
        self.assertEqual(ctx.exception.code, "SAME_ASSESSOR")
        case = cases.decide_entitlement(case, actor=self.assessor2, decision=EN.UPHELD, remedy="repair")
        self.assertEqual(case.entitlement, EN.UPHELD)

    def test_refund_case_closes_only_when_stripe_confirms(self):
        case = self.open()
        cases.decide_entitlement(case, actor=self.assessor, decision=EN.UPHELD, remedy="refund")
        cases.transition(case, S.REVIEW, actor=self.assessor)
        cases.transition(case, S.ASSESSED, actor=self.assessor)
        case = cases.transition(case, S.REFUND, actor=self.assessor)
        with self.assertRaises(cases.CaseRefused) as ctx:
            cases.transition(case, S.CLOSED, actor=self.assessor)
        self.assertEqual(ctx.exception.code, "REFUND_NOT_CONFIRMED")

    def test_stale_version_refused(self):
        case = self.open()
        with self.assertRaises(cases.CaseRefused) as ctx:
            cases.transition(case, S.REVIEW, actor=self.assessor, expected_version=case.version + 5)
        self.assertEqual(ctx.exception.code, "STALE")

    def test_logistics_moves_main_status_and_quarantines_devices(self):
        from apps.inventory import services as inventory

        inventory.record_opening(self.variant, 0, actor=self.assessor, source_ref="Sheet")
        case = self.open(qty=2)
        cases.set_logistics(case, L.LABEL_SENT, actor=self.assessor, evidence_ref="label-1")
        case.refresh_from_db()
        self.assertEqual(case.status, S.RETURN_IN_TRANSIT)
        cases.set_logistics(case, L.RECEIVED, actor=self.assessor)
        case.refresh_from_db()
        self.assertEqual(case.status, S.RECEIVED)
        cases.set_logistics(case, L.QUARANTINED, actor=self.assessor)
        pos = StockPosition.objects.get(variant=self.variant)
        self.assertEqual((pos.on_hand, pos.quarantined), (0, 2))
        with self.assertRaises(cases.CaseRefused):
            cases.set_logistics(case, L.LABEL_SENT, actor=self.assessor)

    def test_events_are_append_only(self):
        case = self.open()
        ev = case.events.first()
        with self.assertRaises(ValueError):
            ev.save()
        with self.assertRaises(ValueError):
            case.delete()

    def test_deadline_queue_fields(self):
        delivered(self.payment, self.device, self.fulfil, days_ago=3)
        case = self.open(reason=ReturnCase.Reason.CHANGE_OF_MIND)
        case.refresh_from_db()
        self.assertEqual(case.next_deadline_label, "return_goods_due")
        self.assertTrue(case.deadline_needs_review)  # refund date waits for goods back
