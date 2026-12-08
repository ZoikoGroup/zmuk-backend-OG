"""CT-004 step 2: the CT-005 case extended with case_kind=REPLACEMENT (CTO Decision v1.1 Q7).

Covers the kind/type/reason rules (service and database), the kind-specific
verification purpose and line lock, the new HOLD_REVIEW status, and that the
CT-005 customer endpoints never show a replacement case.
"""

from datetime import timedelta

from django.db import IntegrityError, transaction as db_transaction
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.sim_change.models import (
    CaseKind, Direction, LineOperationLock, SimChangePlanEligibility, SimTypeChangeCase, StepUpGrant,
)
from apps.sim_change.services import eligibility, line_lock, operations, presenter
from apps.sim_change.services.transitions import TransitionError, open_case, set_fulfilment, transition

from .helpers import CUST, SUP, SYS, TEST_KEYS, S, Staff, make_grant, make_line, make_user, to_stock_reserved

R = CaseKind.REPLACEMENT


@TEST_KEYS
class OpenReplacementTests(TestCase):
    def setUp(self):
        self.owner = make_user()

    def test_physical_replacement_keeps_type(self):
        line = make_line(self.owner)
        case = open_case(owner=self.owner, line=line, to_type="psim", kind=R, reason="damaged")
        self.assertEqual((case.case_kind, case.replacement_reason), (R, "damaged"))
        self.assertEqual((case.from_type, case.to_type, case.direction), ("psim", "psim", Direction.PSIM_TO_PSIM))
        self.assertEqual(case.physical_fulfilment, "")
        self.assertEqual(case.esim_fulfilment, "NOT_REQUIRED")
        lock = LineOperationLock.objects.get(line=line, released_at__isnull=True)
        self.assertEqual((lock.operation, lock.reference), (LineOperationLock.Operation.SIM_REPLACEMENT, str(case.uuid)))
        event = case.events.get(kind="case_opened")
        self.assertEqual(event.detail, {"case_kind": R, "reason": "damaged"})

    def test_esim_replacement(self):
        line = make_line(self.owner, esim=True)
        case = open_case(owner=self.owner, line=line, to_type="esim", kind=R, reason="deleted_esim")
        self.assertEqual(case.direction, Direction.ESIM_TO_ESIM)
        self.assertEqual(case.physical_fulfilment, "NOT_REQUIRED")

    def test_replacement_cannot_change_type(self):
        with self.assertRaises(TransitionError) as ctx:
            open_case(owner=self.owner, line=make_line(self.owner), to_type="esim", kind=R, reason="damaged")
        self.assertEqual(ctx.exception.code, "INVALID_TARGET")

    def test_replacement_needs_a_valid_reason(self):
        for reason in ("", "bored"):
            with self.assertRaises(TransitionError) as ctx:
                open_case(owner=self.owner, line=make_line(self.owner), to_type="psim", kind=R, reason=reason)
            self.assertEqual(ctx.exception.code, "REASON_REQUIRED")

    def test_unknown_kind_refused(self):
        with self.assertRaises(TransitionError) as ctx:
            open_case(owner=self.owner, line=make_line(self.owner), to_type="psim", kind="UPGRADE")
        self.assertEqual(ctx.exception.code, "INVALID_KIND")

    def test_type_change_unchanged(self):
        line = make_line(self.owner)
        case = open_case(owner=self.owner, line=line, to_type="esim", reason="ignored for type changes")
        self.assertEqual((case.case_kind, case.replacement_reason, case.direction), ("TYPE_CHANGE", "", "psim_to_esim"))
        self.assertEqual(LineOperationLock.objects.get(line=line).operation, LineOperationLock.Operation.SIM_TYPE_CHANGE)
        with self.assertRaises(TransitionError):
            open_case(owner=self.owner, line=make_line(self.owner), to_type="psim")

    def test_one_open_case_per_line_across_kinds(self):
        line = make_line(self.owner)
        open_case(owner=self.owner, line=line, to_type="psim", kind=R, reason="lost")
        with self.assertRaises(TransitionError) as ctx:
            open_case(owner=self.owner, line=line, to_type="esim")
        self.assertEqual(ctx.exception.code, "LINE_OPERATION_IN_PROGRESS")


class DirectionTests(TestCase):
    def test_for_case(self):
        self.assertEqual(Direction.for_case(R, "psim", "psim"), Direction.PSIM_TO_PSIM)
        self.assertEqual(Direction.for_case(R, "esim", "esim"), Direction.ESIM_TO_ESIM)
        self.assertEqual(Direction.for_case("TYPE_CHANGE", "esim", "psim"), Direction.ESIM_TO_PSIM)
        with self.assertRaises(ValueError):
            Direction.for_case(R, "psim", "esim")
        with self.assertRaises(ValueError):
            Direction.for_case("TYPE_CHANGE", "psim", "psim")

    def test_plan_matrix_never_allows_a_replacement_direction(self):
        rule = SimChangePlanEligibility(enabled=True, psim_to_esim=True, esim_to_psim=True)
        self.assertTrue(rule.allows(Direction.PSIM_TO_ESIM))
        self.assertFalse(rule.allows(Direction.PSIM_TO_PSIM))
        self.assertFalse(rule.allows(Direction.ESIM_TO_ESIM))


@TEST_KEYS
class DatabaseConstraintTests(TestCase):
    """The database refuses inconsistent rows even if a code path slips."""

    def setUp(self):
        self.owner = make_user()

    def create(self, **values):
        line = make_line(self.owner)
        base = dict(owner=self.owner, line=line, case_kind="TYPE_CHANGE", direction="psim_to_esim",
                    from_type="psim", to_type="esim", replacement_reason="")
        base.update(values)
        with db_transaction.atomic():
            return SimTypeChangeCase.objects.create(**base)

    def test_valid_rows(self):
        self.create()
        self.create(case_kind=R, direction="psim_to_psim", to_type="psim", replacement_reason="stolen")

    def test_invalid_rows(self):
        bad = [
            dict(to_type="psim", direction="psim_to_psim"),                               # type change, same type
            dict(direction="psim_to_psim"),                                               # type change, wrong direction
            dict(replacement_reason="lost"),                                              # type change with reason
            dict(case_kind=R, replacement_reason="lost"),                                 # replacement changes type
            dict(case_kind=R, to_type="psim", direction="psim_to_esim", replacement_reason="lost"),
            dict(case_kind=R, to_type="psim", direction="psim_to_psim"),                  # replacement, no reason
        ]
        for values in bad:
            with self.subTest(values=values), self.assertRaises(IntegrityError):
                self.create(**values)


@TEST_KEYS
class VerificationPurposeTests(TestCase):
    def setUp(self):
        self.owner = make_user()
        self.staff = Staff()

    def to_verify_required(self, case):
        case = transition(case, S.ELIGIBILITY_PENDING, source=SYS)
        return transition(case, S.VERIFY_REQUIRED, source=SYS)

    def test_replacement_needs_replacement_grant(self):
        case = self.to_verify_required(
            open_case(owner=self.owner, line=make_line(self.owner), to_type="psim", kind=R, reason="damaged"))
        wrong = make_grant(case, self.staff.agent, purpose=StepUpGrant.Purpose.SIM_TYPE_CHANGE)
        with self.assertRaises(TransitionError) as ctx:
            transition(case, S.VERIFIED, source=SUP, actor=self.staff.agent, step_up=wrong)
        self.assertEqual(ctx.exception.code, "STEP_UP_MISMATCH")
        right = make_grant(case, self.staff.agent)
        self.assertEqual(right.purpose, StepUpGrant.Purpose.SIM_REPLACEMENT)
        case = transition(case, S.VERIFIED, source=SUP, actor=self.staff.agent, step_up=right)
        self.assertEqual(case.status, S.VERIFIED)

    def test_type_change_refuses_replacement_grant(self):
        case = self.to_verify_required(open_case(owner=self.owner, line=make_line(self.owner), to_type="esim"))
        grant = make_grant(case, self.staff.agent, purpose=StepUpGrant.Purpose.SIM_REPLACEMENT)
        with self.assertRaises(TransitionError):
            transition(case, S.VERIFIED, source=SUP, actor=self.staff.agent, step_up=grant)

    def test_staff_verification_records_replacement_purpose(self):
        operations_group_user = self.staff.agent
        operations_group_user.is_superuser = True
        operations_group_user.save()
        case = self.to_verify_required(
            open_case(owner=self.owner, line=make_line(self.owner), to_type="psim", kind=R, reason="damaged"))
        grant = operations.record_verification(
            case, agent=operations_group_user, method=StepUpGrant.Method.SUPERVISED_SUPPORT,
            assurance=StepUpGrant.Assurance.REFERRED, policy_version="draft-1")
        self.assertEqual(grant.purpose, StepUpGrant.Purpose.SIM_REPLACEMENT)


@TEST_KEYS
class HoldReviewTests(TestCase):
    def setUp(self):
        self.owner = make_user()
        self.staff = Staff()
        self.case = open_case(owner=self.owner, line=make_line(self.owner), to_type="psim", kind=R, reason="lost")

    def test_any_open_case_can_enter_review_and_remembers_where_from(self):
        case = transition(self.case, S.HOLD_REVIEW, source=SUP, reason="tracking mismatch")
        self.assertEqual((case.status, case.held_from_status, case.action_owner), (S.HOLD_REVIEW, S.REQUESTED, "security"))
        self.assertEqual(presenter.customer_message(case)[1], "engineering")
        self.assertNotIn("ready", presenter.customer_message(case)[0].lower())

    def test_one_person_release_is_refused(self):
        case = transition(self.case, S.HOLD_REVIEW, source=SUP)
        manager = make_user("manager", staff=True)
        manager.is_superuser = True
        manager.save()
        with self.assertRaises(TransitionError) as ctx:
            operations.release_hold(case, actor=manager, note="looks fine to me")
        self.assertEqual(ctx.exception.code, "TWO_PERSON_EXCEPTION_REQUIRED")
        case.refresh_from_db()
        self.assertEqual(case.status, S.HOLD_REVIEW)

    def test_customer_cannot_confirm_receipt_during_review(self):
        case = to_stock_reserved(self.case, self.staff)
        case = set_fulfilment(case, "physical", "AWAITING_DISPATCH", source=SUP, actor=self.staff.authoriser)
        case = set_fulfilment(case, "physical", "SHIPPED", source=SUP, actor=self.staff.authoriser,
                              carrier="Royal Mail", tracking_reference="RM1GB")
        case = transition(case, S.HOLD_REVIEW, source=SUP, reason="address changed recently")
        with self.assertRaises(TransitionError) as ctx:
            set_fulfilment(case, "physical", "RECEIPT_CONFIRMED", source=CUST)
        self.assertEqual(ctx.exception.code, "CASE_ON_HOLD")
        # Staff can still record what the courier shows.
        case = set_fulfilment(case, "physical", "DELIVERED", source=SUP)
        self.assertEqual(case.physical_fulfilment, "DELIVERED")

    def test_customer_cannot_put_a_case_in_review(self):
        with self.assertRaises(TransitionError):
            transition(self.case, S.HOLD_REVIEW, source=CUST)


@TEST_KEYS
class Ct005IsolationTests(TestCase):
    """CT-005 endpoints and messages ignore replacement cases."""

    def setUp(self):
        self.owner = make_user()
        self.client = APIClient()
        self.client.force_authenticate(self.owner)
        self.line = make_line(self.owner)
        self.replacement = open_case(owner=self.owner, line=self.line, to_type="psim", kind=R, reason="damaged")

    def test_list_and_detail_hide_replacements(self):
        type_change = open_case(owner=self.owner, line=make_line(self.owner, msisdn="447700900999"), to_type="esim")
        listed = self.client.get("/api/v1/sim-type-changes/").json()["cases"]
        self.assertEqual([c["case_id"] for c in listed], [str(type_change.uuid)])
        self.assertEqual(listed[0]["case_kind"], "TYPE_CHANGE")
        self.assertEqual(self.client.get(f"/api/v1/sim-type-changes/{self.replacement.uuid}/").status_code, 404)
        self.assertEqual(self.client.post(f"/api/v1/sim-type-changes/{self.replacement.uuid}/cancel/").status_code, 404)

    def test_type_change_options_say_another_change_is_in_progress(self):
        result = eligibility.assess(self.owner, self.line, read_supplier=False)
        self.assertIn("LINE_OPERATION_IN_PROGRESS", result.blocked)
        self.assertNotIn("OPEN_REQUEST", result.blocked)


@TEST_KEYS
class StuckLockTests(TestCase):
    def test_finished_replacement_still_holding_the_line_is_reported(self):
        owner = make_user()
        case = open_case(owner=owner, line=make_line(owner), to_type="psim", kind=R, reason="damaged")
        lock = LineOperationLock.objects.get(reference=str(case.uuid))
        SimTypeChangeCase.objects.filter(pk=case.pk).update(status=S.CANCELLED)  # simulate a missed release
        self.assertIn("SIM replacement has ended", line_lock.stuck_reason(lock, now=timezone.now() + timedelta(minutes=1)))
