"""Temporary manual refund register (Addendum v1.1 Q7)."""

from unittest import mock

from django.test import TestCase, override_settings
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient

from apps.orders import payment_verification as pv
from apps.returns.models import ManualRefundEntry, RefundAllocation, ReturnCase, StripeRefund
from apps.returns.services import cases, refund_register as register, refunds
from apps.returns.tests.helpers import device_order, staff
from apps.returns.tests.test_refunds import stripe_refund

M, F, EN, S = ManualRefundEntry.Status, ReturnCase.Financial, ReturnCase.Entitlement, ReturnCase.Status


@override_settings(RETURNS_REFUND_RECORDING_ENABLED=False)
class RegisterTests(TestCase):

    def setUp(self):
        self.assessor = staff("assessor", "Returns: Operations assessor")
        self.maker = staff("maker", "Returns: Finance maker")
        self.checker = staff("checker", "Returns: Finance checker")
        # 2 phones at £199 with a £20 coupon → paid 37800; one returned → 18900 refundable
        self.payment, self.items, _ = device_order(quantity=2, coupon_pence=2000)
        self.case = cases.create_case(self.payment, items=[(self.items[0], 1)], reason=ReturnCase.Reason.FAULTY,
                                      channel=ReturnCase.Channel.PORTAL_GUEST, requested_remedy="refund")
        cases.decide_entitlement(self.case, actor=self.assessor, decision=EN.UPHELD, remedy="refund")
        self.case.refresh_from_db()
        self.stripe = {"re_1": stripe_refund(self.payment, 18900)}
        patcher = mock.patch("apps.orders.payment_verification.retrieve_refund",
                             side_effect=lambda rid: dict(self.stripe[rid]))
        patcher.start()
        self.addCleanup(patcher.stop)

    def enter(self, amount=18900, refund_id="re_1", actor=None, case=None, **kw):
        return register.enter(case or self.case, actor=actor or self.maker, refund_id=refund_id,
                              amount_pence=amount, basis="Pro rata of what was paid", **kw)

    def code(self, fn, *args, **kwargs):
        with self.assertRaises(cases.CaseRefused) as ctx:
            fn(*args, **kwargs)
        return ctx.exception.code

    # ── entering ──

    def test_enter_takes_details_from_stripe(self):
        entry = self.enter()
        self.assertTrue(entry.reference.startswith("MRR-"))
        self.assertEqual((entry.amount_pence, entry.currency, entry.stripe_status, entry.status),
                         (18900, "gbp", "succeeded", M.ENTERED))
        self.assertEqual(entry.payment_intent_id, self.payment.stripe_payment_intent_id)
        self.assertIsNotNone(entry.stripe_created_at)
        self.assertEqual(entry.due_rule, "rejection_refund_due")
        self.assertIsNotNone(entry.due_on)
        self.case.refresh_from_db()
        self.assertEqual(self.case.financial_status, F.PENDING)  # not "Refunded" until checked
        self.assertTrue(self.case.events.filter(kind="manual_refund_entered").exists())

    def test_typed_amount_must_match_stripe(self):
        self.assertEqual(self.code(self.enter, amount=18000), "REFUND_MISMATCH")
        self.assertEqual(ManualRefundEntry.objects.count(), 0)
        self.assertTrue(self.case.events.filter(kind="manual_refund_refused").exists())

    def test_refund_on_another_payment_is_refused(self):
        self.stripe["re_x"] = stripe_refund(self.payment, 18900, refund_id="re_x", intent="pi_someone_else")
        self.assertEqual(self.code(self.enter, refund_id="re_x"), "REFUND_MISMATCH")

    def test_failed_refund_cannot_be_entered(self):
        self.stripe["re_f"] = stripe_refund(self.payment, 18900, refund_id="re_f", status="failed")
        self.assertEqual(self.code(self.enter, refund_id="re_f"), "REFUND_MISMATCH")

    def test_case_cap(self):
        self.stripe["re_big"] = stripe_refund(self.payment, 18901, refund_id="re_big")
        self.assertEqual(self.code(self.enter, amount=18901, refund_id="re_big"), "REFUND_MISMATCH")
        self.stripe["re_a"] = stripe_refund(self.payment, 10000, refund_id="re_a")
        self.stripe["re_b"] = stripe_refund(self.payment, 8901, refund_id="re_b")
        self.enter(amount=10000, refund_id="re_a", completes_case=False)
        self.assertEqual(self.code(self.enter, amount=8901, refund_id="re_b"), "REFUND_MISMATCH")
        self.assertEqual(register.case_remaining(self.case), 8900)

    def test_same_refund_only_once(self):
        self.enter()
        self.assertEqual(self.code(self.enter), "REFUND_MISMATCH")

    def test_needs_upheld_decision_and_right_people(self):
        other = cases.create_case(self.payment, items=[(self.items[0], 1)], reason=ReturnCase.Reason.FAULTY,
                                  channel=ReturnCase.Channel.PORTAL_GUEST)
        self.assertEqual(self.code(self.enter, case=other), "NOT_UPHELD")
        self.assertEqual(self.code(self.enter, actor=self.checker), "NOT_AUTHORISED")
        both = staff("both", "Returns: Operations assessor", "Returns: Finance maker")
        payment, items, _ = device_order(sku="PH-9")
        case = cases.create_case(payment, items=[(items[0], 1)], reason=ReturnCase.Reason.FAULTY,
                                 channel=ReturnCase.Channel.PORTAL_GUEST)
        cases.decide_entitlement(case, actor=both, decision=EN.UPHELD)
        case.refresh_from_db()
        self.stripe["re_9"] = stripe_refund(payment, 19900, refund_id="re_9")
        self.assertEqual(self.code(self.enter, case=case, actor=both, refund_id="re_9", amount=19900),
                         "SAME_PERSON")

    def test_basis_and_amount_required(self):
        with self.assertRaises(cases.CaseRefused):
            register.enter(self.case, actor=self.maker, refund_id="re_1", amount_pence=18900, basis=" ")
        self.assertEqual(self.code(register.enter, self.case, actor=self.maker, refund_id="ch_1",
                                   amount_pence=18900, basis="x"), "BAD_INPUT")

    @override_settings(RETURNS_REFUND_RECORDING_ENABLED=True)
    def test_register_closes_when_recording_is_on(self):
        self.assertEqual(self.code(self.enter), "REGISTER_CLOSED")

    def test_stripe_down_changes_nothing(self):
        with mock.patch("apps.orders.payment_verification.retrieve_refund",
                        side_effect=pv.StripeUnavailable("down")):
            with self.assertRaises(pv.StripeUnavailable):
                self.enter()
        self.assertEqual(ManualRefundEntry.objects.count(), 0)

    # ── checking ──

    def test_check_by_a_different_person_lets_the_case_close(self):
        entry = self.enter()
        self.assertEqual(self.code(register.check, entry, actor=self.maker), "NOT_AUTHORISED")
        entry = register.check(entry, actor=self.checker, note="Matches the Stripe dashboard")
        self.assertEqual((entry.status, entry.checked_by_id), (M.CHECKED, self.checker.pk))
        self.case.refresh_from_db()
        self.assertEqual(self.case.financial_status, F.SUCCEEDED)
        cases.transition(self.case, S.REVIEW, actor=self.assessor)
        cases.transition(self.case, S.ASSESSED, actor=self.assessor)
        cases.transition(self.case, S.REFUND, actor=self.assessor)
        case = cases.transition(self.case, S.CLOSED, actor=self.assessor)  # REFUND_NOT_CONFIRMED is not raised
        self.assertEqual(case.status, S.CLOSED)

    def test_maker_cannot_check_own_entry(self):
        both = staff("both", "Returns: Finance maker", "Returns: Finance checker")
        entry = self.enter(actor=both)
        self.assertEqual(self.code(register.check, entry, actor=both), "SAME_PERSON")

    def test_check_refused_if_stripe_now_says_failed(self):
        entry = self.enter()
        self.stripe["re_1"]["status"] = "failed"
        self.assertEqual(self.code(register.check, entry, actor=self.checker), "REFUND_MISMATCH")
        entry.refresh_from_db()
        self.assertEqual((entry.status, entry.stripe_status), (M.ENTERED, "failed"))
        self.case.refresh_from_db()
        self.assertEqual(self.case.financial_status, F.FAILED)

    def test_partial_refund_stays_partial(self):
        self.stripe["re_a"] = stripe_refund(self.payment, 10000, refund_id="re_a")
        entry = self.enter(amount=10000, refund_id="re_a", completes_case=False)
        register.check(entry, actor=self.checker)
        self.case.refresh_from_db()
        self.assertEqual(self.case.financial_status, F.PARTIALLY_REFUNDED)

    def test_pending_then_refresh_to_succeeded(self):
        self.stripe["re_1"]["status"] = "pending"
        entry = register.check(self.enter(), actor=self.checker)
        self.case.refresh_from_db()
        self.assertEqual(self.case.financial_status, F.PENDING)
        self.stripe["re_1"]["status"] = "succeeded"
        entry = register.refresh(entry, actor=self.maker)
        self.assertEqual(entry.stripe_status, "succeeded")
        self.case.refresh_from_db()
        self.assertEqual(self.case.financial_status, F.SUCCEEDED)

    # ── query, resubmit, void ──

    def test_query_resubmit_and_void(self):
        entry = self.enter()
        self.assertEqual(self.code(register.query, entry, actor=self.checker, note=""), "NOTE_REQUIRED")
        entry = register.query(entry, actor=self.checker, note="Basis doesn't show the coupon")
        self.assertEqual(entry.status, M.QUERIED)
        entry = register.resubmit(entry, actor=self.maker, note="Coupon split pro rata: see basis")
        self.assertEqual(entry.status, M.ENTERED)
        entry = register.void(entry, actor=self.maker, reason="Entered against the wrong case")
        self.assertEqual(entry.status, M.VOIDED)
        self.case.refresh_from_db()
        self.assertEqual(self.case.financial_status, F.NONE)
        self.enter()  # a voided entry can be entered again correctly

    def test_checked_entry_cannot_be_voided(self):
        entry = register.check(self.enter(), actor=self.checker)
        self.assertEqual(self.code(register.void, entry, actor=self.maker, reason="oops"), "TOO_LATE")

    def test_entries_are_never_deleted_or_rewritten(self):
        entry = self.enter()
        with self.assertRaises(ValueError):
            entry.delete()
        entry.amount_pence = 1
        with self.assertRaises(ValueError):
            entry.save(update_fields=["amount_pence"])
        with self.assertRaises(ValueError):
            entry.save()

    # ── link to the full flow ──

    def test_full_flow_cannot_record_a_registered_refund(self):
        self.enter()
        with override_settings(RETURNS_REFUND_RECORDING_ENABLED=True):
            ri = self.case.items.get()
            alloc = refunds.propose_allocation(self.case, actor=self.maker, basis="x",
                                               lines=[(ri, ri.order_item, 100, RefundAllocation.Kind.ITEM)])[0]
            refunds.approve_allocation(alloc, actor=self.checker)
            self.stripe["re_1"]["amount"] = 100
            with self.assertRaises(cases.CaseRefused) as ctx:
                refunds.record_stripe_refund(self.case, actor=self.maker, refund_id="re_1", allocations=[alloc])
            self.assertIn("manual refund register", ctx.exception.message)

    def test_order_cap_counts_register_once(self):
        self.enter()
        self.assertEqual(refunds._recorded_total(self.payment.pk), 18900)
        StripeRefund.objects.create(refund_id="re_1", payment=self.payment,
                                    payment_intent_id=self.payment.stripe_payment_intent_id, amount_pence=18900,
                                    currency="gbp", status="succeeded")
        self.assertEqual(refunds._recorded_total(self.payment.pk), 18900)  # not 37800


@override_settings(RETURNS_REFUND_RECORDING_ENABLED=False, RETURNS_STAFF_API_ENABLED=True)
class RegisterApiTests(TestCase):
    def setUp(self):
        self.assessor = staff("assessor", "Returns: Operations assessor")
        self.maker = staff("maker", "Returns: Finance maker")
        self.checker = staff("checker", "Returns: Finance checker")
        self.payment, self.items, _ = device_order()
        self.case = cases.create_case(self.payment, items=[(self.items[0], 1)], reason=ReturnCase.Reason.FAULTY,
                                      channel=ReturnCase.Channel.PORTAL_GUEST)
        cases.decide_entitlement(self.case, actor=self.assessor, decision=EN.UPHELD, remedy="refund")
        self.stripe = {"re_9": stripe_refund(self.payment, 19900, refund_id="re_9")}
        patcher = mock.patch("apps.orders.payment_verification.retrieve_refund",
                             side_effect=lambda rid: dict(self.stripe[rid]))
        patcher.start()
        self.addCleanup(patcher.stop)

    def client_for(self, user):
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Token {Token.objects.create(user=user).key}")
        return client

    def test_enter_list_check(self):
        base = "/api/v1/returns/staff/"
        maker, checker = self.client_for(self.maker), self.client_for(self.checker)
        res = maker.post(f"{base}cases/{self.case.reference}/manual-refunds/",
                         {"refund_id": "re_9", "amount_pence": 19900, "basis": "Full price paid"}, format="json")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(len(res.data["manual_refunds"]), 1)
        self.assertEqual(res.data["manual_refund_remaining_pence"], 0)
        ref = res.data["manual_refunds"][0]["reference"]
        listing = checker.get(f"{base}manual-refunds/")
        self.assertEqual((listing.status_code, listing.data["count"], listing.data["register_open"]),
                         (200, 1, True))
        self.assertEqual(maker.post(f"{base}manual-refunds/{ref}/check/", {}, format="json").status_code, 403)
        res = checker.post(f"{base}manual-refunds/{ref}/check/", {"note": "ok"}, format="json")
        self.assertEqual((res.status_code, res.data["status"]), (200, M.CHECKED))
        self.assertEqual(self.client_for(self.assessor).get(f"{base}manual-refunds/").status_code, 403)

    def test_mismatch_is_409_and_bad_input_400(self):
        maker = self.client_for(self.maker)
        url = f"/api/v1/returns/staff/cases/{self.case.reference}/manual-refunds/"
        res = maker.post(url, {"refund_id": "re_9", "amount_pence": 100, "basis": "x"}, format="json")
        self.assertEqual((res.status_code, res.data["code"]), (409, "REFUND_MISMATCH"))
        res = maker.post(url, {"refund_id": "re_9", "basis": "x"}, format="json")
        self.assertEqual(res.status_code, 400)
