"""Replacement eligibility and case creation (CT-004 step 5: v1.1 Q3/Q5/Q13/Q14/Q16)."""

from unittest import mock

from django.contrib.auth.models import Permission
from django.test import TestCase, override_settings
from django.utils import timezone

from apps.add_line.models import Line
from apps.sim_change.models import LineOperationLock, LineSecurityIncident
from apps.sim_change.services import incidents, quote, replacement
from apps.sim_change.services import requests as req
from apps.sim_change.services.supplier import LineRead
from apps.sim_change.services.transitions import TransitionError, open_case, transition

from .helpers import SYS, SUP, TEST_KEYS, S, make_grant, make_line, make_user

READ = "apps.sim_change.services.supplier.read_line"
ALERT = "core.notify.notify_team_of_security_incident"
ON = override_settings(SIM_REPLACEMENT_MODE="on")
ESIM_DEVICE = dict.fromkeys(quote.ESIM_DEVICE_CHECKS, True)
ADDRESS = {"line1": "1 High Street", "town": "London", "postcode": "SW1A 1AA"}


def give(user, *codenames):
    user.user_permissions.add(*Permission.objects.filter(content_type__app_label="sim_change",
                                                         codename__in=codenames))
    return type(user).objects.get(pk=user.pk)  # fresh permission cache


def read(status="Active", active=True, matches=True, ok=True, sim_id=None):
    return LineRead(ok=ok, supplier_status=status, active=active, msisdn_matches=matches,
                    read_at=timezone.now(), correlation_id="rd-1", sim_id=sim_id)


@TEST_KEYS
class ReplacementTestBase(TestCase):
    def setUp(self):
        self.owner = make_user("owner")
        self.psim_line = make_line(self.owner)
        self.esim_line = make_line(self.owner, esim=True, msisdn="447700900222")
        self.agent = give(make_user("agent", staff=True), "manage_cases", "report_security_incident")
        self.ops = give(make_user("ops", staff=True), "execute_bar")
        patcher = mock.patch(ALERT)
        patcher.start()
        self.addCleanup(patcher.stop)

    def assess(self, line, reason, supplier_read=None, **kw):
        with mock.patch(READ, return_value=supplier_read or read()):
            return replacement.assess(self.owner, line, reason=reason, **kw)

    def bar(self, line):
        incident, _ = incidents.report(line, reported_by=self.agent, reason="stolen", channel="assisted")
        incidents.record_bar_execution(incident, executor=self.ops, ticket_reference="OPS-1", status_before_bar="active")
        return incidents.confirm_bar(incident, read=read(status="Suspended", active=False, sim_id=line.sim_id))


class WhoMayAskTests(ReplacementTestBase):
    def test_customers_are_sent_to_an_agent_by_default(self):
        result = self.assess(self.psim_line, "damaged")
        self.assertEqual(result.blocked, ["ASSISTED_ONLY"])
        self.assertTrue(self.assess(self.psim_line, "damaged", assisted=True).eligible)

    @ON
    def test_damaged_sim_and_deleted_esim_are_self_service_when_on(self):
        self.assertTrue(self.assess(self.psim_line, "damaged").eligible)
        result = self.assess(self.esim_line, "deleted_esim")
        self.assertTrue(result.eligible)
        self.assertEqual((result.direction, result.target_type), ("esim_to_esim", "esim"))

    @ON
    def test_lost_stolen_other_and_legacy_lines_need_an_agent(self):
        self.assertIn("ASSISTED_ONLY", self.assess(self.psim_line, "other").blocked)
        self.assertIn("ASSISTED_ONLY", self.assess(self.psim_line, "lost").blocked)
        Line.objects.filter(pk=self.psim_line.pk).update(source=Line.Source.LEGACY_CLAIM)
        self.psim_line.refresh_from_db()
        result = self.assess(self.psim_line, "damaged")
        self.assertIn("ASSISTED_ONLY", result.blocked)
        self.assertIn("LEGACY_CLAIMED_LINE", self.assess(self.psim_line, "damaged", assisted=True).risk_flags)

    @ON
    def test_reason_must_match_the_sim(self):
        self.assertIn("REASON_NOT_FOR_SIM_TYPE", self.assess(self.psim_line, "deleted_esim").blocked)
        self.assertIn("REASON_NOT_FOR_SIM_TYPE", self.assess(self.esim_line, "damaged").blocked)
        self.assertEqual(self.assess(self.psim_line, "bored").blocked, ["INVALID_REASON"])

    def test_feature_off(self):
        with override_settings(SIM_REPLACEMENT_MODE="off"):
            self.assertEqual(self.assess(self.psim_line, "damaged", assisted=True).blocked, ["FEATURE_DISABLED"])


class LineStateTests(ReplacementTestBase):
    def test_pending_activation_is_blocked(self):
        Line.objects.filter(pk=self.psim_line.pk).update(status=Line.Status.PENDING_ACTIVATION)
        self.psim_line.refresh_from_db()
        self.assertIn("LINE_PENDING_ACTIVATION", self.assess(self.psim_line, "damaged", assisted=True).blocked)

    def test_suspension_needs_review(self):
        Line.objects.filter(pk=self.psim_line.pk).update(status=Line.Status.SUSPENDED)
        self.psim_line.refresh_from_db()
        self.assertIn("LINE_SUSPENDED_REVIEW", self.assess(self.psim_line, "damaged", assisted=True).blocked)

    def test_supplier_read_must_agree(self):
        result = self.assess(self.psim_line, "damaged", supplier_read=read(ok=False), assisted=True)
        self.assertIn("SUPPLIER_STATUS_UNAVAILABLE", result.blocked)
        result = self.assess(self.psim_line, "damaged", supplier_read=read(matches=False), assisted=True)
        self.assertIn("SUPPLIER_MISMATCH", result.blocked)

    def test_other_change_on_the_line_blocks(self):
        open_case(owner=self.owner, line=self.psim_line, to_type="esim")
        self.assertIn("LINE_OPERATION_IN_PROGRESS", self.assess(self.psim_line, "damaged", assisted=True).blocked)

    def test_second_replacement_is_an_open_request(self):
        open_case(owner=self.owner, line=self.psim_line, to_type="psim", kind="REPLACEMENT", reason="damaged")
        self.assertIn("OPEN_REQUEST", self.assess(self.psim_line, "damaged", assisted=True).blocked)


class LostStolenTests(ReplacementTestBase):
    def test_needs_a_report_then_a_confirmed_bar(self):
        self.assertIn("INCIDENT_REQUIRED", self.assess(self.psim_line, "stolen", assisted=True).blocked)
        incidents.report(self.psim_line, reported_by=self.agent, reason="stolen", channel="assisted")
        self.assertIn("BAR_NOT_CONFIRMED", self.assess(self.psim_line, "stolen", assisted=True).blocked)

    def test_barred_line_is_eligible_without_unbarring_and_is_high_risk(self):
        self.bar(self.psim_line)
        result = self.assess(self.psim_line, "stolen", assisted=True,
                             supplier_read=read(status="Suspended", active=False))
        self.assertTrue(result.eligible, result.blocked)
        self.assertIn("LOST_STOLEN_REPLACEMENT", result.risk_flags)
        self.assertEqual(result.risk_tier, "high")

    def test_barred_line_whose_supplier_read_is_active_again_is_blocked(self):
        self.bar(self.psim_line)
        result = self.assess(self.psim_line, "stolen", assisted=True)
        self.assertIn("SUPPLIER_NOT_BARRED", result.blocked)

    def test_frozen_line_refuses_a_non_security_replacement(self):
        self.bar(self.psim_line)
        result = self.assess(self.psim_line, "damaged", assisted=True,
                             supplier_read=read(status="Suspended", active=False))
        self.assertIn("LINE_OPERATION_IN_PROGRESS", result.blocked)

    def test_agent_replacement_supersedes_the_pre_empted_type_change(self):
        type_change = open_case(owner=self.owner, line=self.psim_line, to_type="esim")
        transition(type_change, S.ELIGIBILITY_PENDING, source=SYS)
        incident = self.bar(self.psim_line)
        type_change.refresh_from_db()
        self.assertEqual(type_change.status, S.HOLD_FRAUD)

        with mock.patch(READ, return_value=read(status="Suspended", active=False)):
            case = replacement.create_assisted(self.agent, self.psim_line,
                                               {"reason": "stolen", "note": "Customer called, ID checked",
                                                "delivery_address": ADDRESS})
        type_change.refresh_from_db()
        self.assertEqual(type_change.status, S.CANCELLED)
        self.assertEqual((case.case_kind, case.replacement_reason, case.status), ("REPLACEMENT", "stolen",
                                                                                 S.VERIFY_REQUIRED))
        self.assertIn("LOST_STOLEN_REPLACEMENT", case.risk_flags)
        self.assertEqual(case.status_source, "system")
        self.assertEqual(case.events.get(kind="case_opened").status_source, "support")
        lock = LineOperationLock.objects.get(line=self.psim_line, released_at__isnull=True)
        self.assertEqual((lock.operation, lock.reference), ("sim_replacement", str(case.uuid)))
        incident.refresh_from_db()
        self.assertEqual(incident.replacement_case_id, case.pk)
        self.assertEqual(incident.status, LineSecurityIncident.Status.BARRED)  # still barred


class CreateTests(ReplacementTestBase):
    def test_assisted_needs_permission_and_a_note(self):
        plain = make_user("plain", staff=True)
        with self.assertRaises(TransitionError) as ctx:
            replacement.create_assisted(plain, self.psim_line, {"reason": "damaged", "note": "x"})
        self.assertEqual(ctx.exception.code, "PERMISSION_DENIED")
        with self.assertRaises(TransitionError) as ctx:
            replacement.create_assisted(self.agent, self.psim_line, {"reason": "damaged"})
        self.assertEqual(ctx.exception.code, "NOTE_REQUIRED")

    def test_customer_blocked_by_default(self):
        with mock.patch(READ, return_value=read()), self.assertRaises(TransitionError) as ctx:
            replacement.create_request(self.owner, self.esim_line, {"reason": "deleted_esim"})
        self.assertEqual((ctx.exception.code, ctx.exception.http_status), ("ASSISTED_ONLY", 403))

    @ON
    def test_customer_request_with_signed_free_quote(self):
        with mock.patch(READ, return_value=read()):
            result = replacement.assess(self.owner, self.esim_line, reason="deleted_esim")
            signed = replacement.build_quote(self.owner, result, device=ESIM_DEVICE)
            self.assertEqual(signed["charge"]["status"], "NO_CHARGE")
            self.assertEqual(signed["case_kind"], "REPLACEMENT")
            case = replacement.create_request(self.owner, self.esim_line, {
                "reason": "deleted_esim", "device": ESIM_DEVICE, "quote": signed,
                "consent": {"accepted": True, "wording_version": _consent_version()},
            })
        self.assertEqual((case.status, case.case_kind, case.direction), (S.VERIFY_REQUIRED, "REPLACEMENT",
                                                                         "esim_to_esim"))
        self.assertEqual(case.quote_hash, signed["quote_hash"])

    @ON
    def test_quote_signed_for_another_reason_is_rejected(self):
        with mock.patch(READ, return_value=read()):
            result = replacement.assess(self.owner, self.psim_line, reason="other", assisted=True)
            signed = replacement.build_quote(self.owner, result,
                                             device={"device_takes_physical_sim": True})
            with self.assertRaises(TransitionError) as ctx:
                replacement.create_request(self.owner, self.psim_line, {
                    "reason": "damaged", "device": {"device_takes_physical_sim": True}, "quote": signed,
                    "consent": {"accepted": True, "wording_version": _consent_version()},
                    "delivery_address": ADDRESS,
                })
        self.assertEqual(ctx.exception.code, "QUOTE_CHANGED")

    def test_requote_after_verification_uses_replacement_rules(self):
        with mock.patch(READ, return_value=read()):
            case = replacement.create_assisted(self.agent, self.esim_line,
                                               {"reason": "deleted_esim", "note": "Phone call, ID checked"})
        case = transition(case, S.VERIFIED, source=SUP, actor=self.agent, step_up=make_grant(case, self.agent))
        case = req.requote_after_verification(case, actor=self.agent)
        self.assertEqual(case.status, S.AWAITING_CONFIRMATION)
        self.assertEqual(case.quote["charge"]["status"], "NO_CHARGE")
        self.assertEqual(case.quote["reason"], "deleted_esim")

    def test_type_change_quote_is_unchanged(self):
        from apps.sim_change.services import eligibility

        with mock.patch(READ, return_value=read()):
            result = eligibility.assess(self.owner, self.psim_line, read_supplier=False)
        content = quote._content(result, "2026-12-08T12:00:00+00:00")
        self.assertNotIn("case_kind", content)
        self.assertEqual(content["charge"]["status"], "NOT_SHOWN")


def _consent_version():
    from django.conf import settings

    return settings.SIM_CHANGE_CONSENT_VERSION
