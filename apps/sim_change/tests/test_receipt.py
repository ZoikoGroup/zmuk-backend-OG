"""Shared physical-SIM handover check (CT-004 Final Clarification V1.2 §5, §9).

Acceptance tests covered:
* CT-004 and CT-005: a guessed, exposed or replayed ICCID does not authorise
  a swap; missing courier evidence causes HOLD_REVIEW.
* Courier tracking must match the same case, stock and approved destination;
  an enhanced-review override needs two different staff.
"""

from django.test import TestCase

from apps.security.models import AccountSecurityEvent, SuspiciousReport
from apps.sim_change.models import CaseKind, HandoverException, ProviderCommand, SwapSimStock
from apps.sim_change.services import commands, receipt
from apps.sim_change.services.transitions import TransitionError, open_case, transition

from .helpers import (
    SUP, TEST_KEYS, TRACKING, S, Staff, deliver_physical, make_line, make_user, ship_physical, to_stock_reserved,
)


@TEST_KEYS
class HandoverTestBase(TestCase):
    kind = "TYPE_CHANGE"

    def setUp(self):
        self.owner = make_user()
        self.staff = Staff()
        self.security_a = make_user("sec_a", staff=True)
        self.security_b = make_user("sec_b", staff=True)
        if self.kind == CaseKind.REPLACEMENT:
            case = open_case(owner=self.owner, line=make_line(self.owner), to_type="psim",
                             kind=CaseKind.REPLACEMENT, reason="damaged")
        else:
            case = open_case(owner=self.owner, line=make_line(self.owner, esim=True), to_type="psim")
        self.case = to_stock_reserved(case, self.staff)

    def check(self, case, **overrides):
        values = dict(actor=self.staff.executor, tracking_reference_checked=TRACKING, outcome="DELIVERED",
                      destination_matches=True, evidence_reference="POD-1")
        values.update(overrides)
        receipt.record_courier_check(case, **values)
        case.refresh_from_db()
        return case

    def authorise(self, case):
        return commands.authorise_swap(case, authoriser=self.staff.authoriser)


class FullHandoverTests(HandoverTestBase):
    def test_all_four_checks_release_the_swap(self):
        case = deliver_physical(self.case, self.staff)
        self.assertTrue(receipt.evaluate(case).passed)
        self.assertEqual(self.authorise(case).status, ProviderCommand.Status.PENDING)

    def test_each_missing_piece_blocks(self):
        case = ship_physical(self.case, self.staff)
        result = receipt.evaluate(case)
        self.assertIn(receipt.CUSTOMER_NOT_CONFIRMED, result.incomplete)
        self.assertIn(receipt.COURIER_CHECK_MISSING, result.review_reasons)
        with self.assertRaises(TransitionError) as ctx:
            self.authorise(case)
        self.assertEqual(ctx.exception.code, "HANDOVER_NOT_PROVEN")
        self.assertFalse(ProviderCommand.objects.exists())

    def test_stock_chain_must_link_to_this_case(self):
        case = deliver_physical(self.case, self.staff)
        SwapSimStock.objects.filter(reserved_case=case).update(supplier_check_reference="")
        self.assertIn(receipt.STOCK_NOT_LINKED, receipt.evaluate(case).incomplete)
        with self.assertRaises(TransitionError):
            self.authorise(case)

    def test_courier_check_moves_shipped_to_delivered(self):
        case = self.check(ship_physical(self.case, self.staff))
        self.assertEqual(case.physical_fulfilment, "DELIVERED")
        self.assertEqual(case.courier_checks.get().checked_by, self.staff.executor)


class IccidIsNotProofTests(HandoverTestBase):
    def test_knowing_the_iccid_never_releases_the_swap(self):
        case = ship_physical(self.case, self.staff)
        # Someone who has seen the ICCID can't use it: nothing accepts it any more.
        with self.assertRaises(TypeError):
            from apps.sim_change.services import requests as req
            req.confirm_receipt(self.owner, case, case.new_sim.iccid)
        with self.assertRaises(TransitionError):
            self.authorise(case)

    def test_only_the_owner_can_confirm(self):
        case = ship_physical(self.case, self.staff)
        with self.assertRaises(TransitionError) as ctx:
            receipt.confirm_by_customer(make_user("mallory"), case)
        self.assertEqual(ctx.exception.code, "NOT_PERMITTED")


class ReviewTests(HandoverTestBase):
    def test_missing_courier_evidence_goes_to_review(self):
        case = receipt.confirm_by_customer(self.owner, ship_physical(self.case, self.staff))
        with self.assertRaises(TransitionError) as ctx:
            self.authorise(case)
        self.assertEqual(ctx.exception.code, "HANDOVER_REVIEW_REQUIRED")
        case.refresh_from_db()
        self.assertEqual(case.status, S.HOLD_REVIEW)

    def test_wrong_tracking_reference_goes_to_review_at_once(self):
        case = self.check(ship_physical(self.case, self.staff), tracking_reference_checked="RM999GB")
        self.assertEqual(case.status, S.HOLD_REVIEW)
        self.assertIn(receipt.TRACKING_MISMATCH, receipt.evaluate(case).review_reasons)

    def test_wrong_destination_goes_to_review(self):
        case = self.check(ship_physical(self.case, self.staff), destination_matches=False)
        self.assertEqual(case.status, S.HOLD_REVIEW)

    def test_not_delivered_waits_until_customer_claims_receipt(self):
        case = self.check(ship_physical(self.case, self.staff), outcome="IN_TRANSIT")
        self.assertEqual((case.status, case.physical_fulfilment), (S.STOCK_RESERVED, "SHIPPED"))
        case = receipt.confirm_by_customer(self.owner, case)
        case = self.check(case, outcome="IN_TRANSIT")
        self.assertEqual(case.status, S.HOLD_REVIEW)

    def test_recent_address_change_and_fraud_flags(self):
        AccountSecurityEvent.objects.create(user=self.owner, kind=AccountSecurityEvent.Kind.BILLING_ADDRESS_CHANGED)
        case = deliver_physical(self.case, self.staff)
        self.assertEqual(case.status, S.HOLD_REVIEW)
        self.assertIn(receipt.RECENT_ADDRESS_CHANGE, receipt.evaluate(case).review_reasons)

    def test_security_report_is_a_fraud_flag(self):
        SuspiciousReport.objects.create(user=self.owner, note="not me")
        case = deliver_physical(self.case, self.staff)
        self.assertIn(receipt.FRAUD_FLAG, receipt.evaluate(case).review_reasons)

    def test_line_ownership_change_blocks(self):
        case = deliver_physical(self.case, self.staff)
        case.line.owner = make_user("newowner")
        case.line.save(update_fields=["owner"])
        self.assertIn(receipt.OWNERSHIP_UNVERIFIED, receipt.evaluate(case).review_reasons)


class TwoPersonExceptionTests(HandoverTestBase):
    def in_review(self):
        case = self.check(ship_physical(self.case, self.staff), destination_matches=False)
        case = receipt.confirm_by_customer(self.owner, case) if case.status != S.HOLD_REVIEW else case
        self.assertEqual(case.status, S.HOLD_REVIEW)
        return case

    def test_same_person_cannot_approve(self):
        case = self.in_review()
        exception = receipt.request_exception(case, actor=self.security_a, method="documented_exception",
                                              reason="Customer moved; courier confirmed neighbour signed")
        with self.assertRaises(TransitionError) as ctx:
            receipt.approve_exception(exception, approver=self.security_a)
        self.assertEqual(ctx.exception.code, "SEPARATION_OF_DUTIES")
        case.refresh_from_db()
        self.assertEqual(case.status, S.HOLD_REVIEW)

    def test_two_people_resume_the_case_and_waive_only_listed_problems(self):
        case = self.in_review()
        exception = receipt.request_exception(case, actor=self.security_a, method="assisted_possession",
                                              reason="Possession confirmed on assisted call")
        self.assertEqual(exception.covered_codes, [receipt.DESTINATION_MISMATCH])
        case = receipt.approve_exception(exception, approver=self.security_b)
        self.assertEqual(case.status, S.STOCK_RESERVED)
        # The exception never stands in for the customer's own confirmation.
        result = receipt.evaluate(case)
        self.assertEqual(result.waived, [receipt.DESTINATION_MISMATCH])
        self.assertEqual(result.incomplete, [receipt.CUSTOMER_NOT_CONFIRMED])
        case = receipt.confirm_by_customer(self.owner, case)
        self.assertTrue(receipt.evaluate(case).passed)
        self.assertEqual(self.authorise(case).status, ProviderCommand.Status.PENDING)

    def test_a_new_problem_after_the_exception_still_blocks(self):
        case = self.in_review()
        exception = receipt.request_exception(case, actor=self.security_a, method="documented_exception", reason="ok")
        case = receipt.approve_exception(exception, approver=self.security_b)
        case = receipt.confirm_by_customer(self.owner, case)
        SuspiciousReport.objects.create(user=self.owner, note="not me")
        with self.assertRaises(TransitionError):
            self.authorise(case)
        case.refresh_from_db()
        self.assertEqual(case.status, S.HOLD_REVIEW)

    def test_withdrawn_exception_waives_nothing(self):
        case = self.in_review()
        exception = receipt.request_exception(case, actor=self.security_a, method="documented_exception", reason="ok")
        receipt.approve_exception(exception, approver=self.security_b)
        receipt.withdraw_exception(exception, actor=self.security_a, reason="new information")
        case.refresh_from_db()
        self.assertEqual(receipt.evaluate(case).waived, [])

    def test_exception_only_in_review_and_one_pending_at_a_time(self):
        with self.assertRaises(TransitionError):
            receipt.request_exception(self.case, actor=self.security_a, method="documented_exception", reason="x")
        case = self.in_review()
        receipt.request_exception(case, actor=self.security_a, method="documented_exception", reason="x")
        with self.assertRaises(TransitionError) as ctx:
            receipt.request_exception(case, actor=self.security_b, method="documented_exception", reason="y")
        self.assertEqual(ctx.exception.code, "EXCEPTION_PENDING")
        self.assertEqual(HandoverException.objects.count(), 1)


class ReplacementHandoverTests(FullHandoverTests):
    """The same rules for a CT-004 same-type replacement."""

    kind = CaseKind.REPLACEMENT


class ReplacementReviewTests(ReviewTests):
    kind = CaseKind.REPLACEMENT


@TEST_KEYS
class EsimIsOutOfScopeTests(TestCase):
    def test_esim_cases_have_no_handover_check(self):
        owner = make_user()
        case = open_case(owner=owner, line=make_line(owner), to_type="esim")
        self.assertFalse(receipt.applies(case))
        self.assertTrue(receipt.evaluate(case).passed)
        with self.assertRaises(TransitionError):
            transition(case, S.HOLD_REVIEW, source="customer")
        self.assertEqual(transition(case, S.HOLD_REVIEW, source=SUP).status, S.HOLD_REVIEW)
