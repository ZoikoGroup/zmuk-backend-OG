"""Lost / stolen SIM incident: report, freeze, pre-emption, bar, restore,
may_restore (CT-004 v1.1 Q2/Q5, V1.2 §2–§4, Lost SIM Engineering Handoff)."""

from datetime import timedelta
from unittest import mock

from django.contrib.auth.models import Permission
from django.db import transaction
from django.test import RequestFactory, TestCase, override_settings
from django.utils import timezone
from rest_framework.authtoken.models import Token

from apps.add_line.models import Line
from apps.security.models import AccountSecurityEvent
from apps.sim_change.models import (
    IncidentCommand, IncidentSupplierRead, LineOperationLock, LineSecurityIncident, SimTypeChangeCase,
)
from apps.sim_change.services import incidents, line_lock
from apps.sim_change.services.incidents import IncidentError
from apps.sim_change.services.supplier import LineRead
from apps.sim_change.services.transitions import open_case, transition
from apps.sims.models import Sim

from .helpers import (
    POLL, SYS, TEST_KEYS, S, Staff, make_evidence, make_line, make_user, to_stock_reserved, to_swap_in_progress,
)

I = LineSecurityIncident.Status
C = IncidentCommand.Status
ALERT = "core.notify.notify_team_of_security_incident"
SECURITY_ALERT = "core.notify.notify_security_of_unusual_session"
RESTORE_ON = override_settings(SIM_SECURITY_RESTORE_ENABLED=True)
SELF_REPORT_ON = override_settings(SIM_SECURITY_SELF_REPORT_ENABLED=True)


def give(user, *codenames):
    user.user_permissions.add(*Permission.objects.filter(content_type__app_label="sim_change",
                                                         codename__in=codenames))
    # Clear Django's per-object permission cache.
    for attr in ("_perm_cache", "_user_perm_cache"):
        if hasattr(user, attr):
            delattr(user, attr)
    return user


def barred_read(line, **overrides):
    """A fresh supplier read of `line`'s current SIM showing it suspended."""
    values = dict(ok=True, supplier_status="Suspended", active=False, msisdn_matches=True,
                  read_at=timezone.now(), correlation_id="rd-1", sim_id=line.sim_id)
    values.update(overrides)
    return LineRead(**values)


def active_read(line, **overrides):
    return barred_read(line, supplier_status="Active", active=True, **overrides)


@TEST_KEYS
@SELF_REPORT_ON
class IncidentTestBase(TestCase):
    def setUp(self):
        self.owner = make_user("owner")
        self.line = make_line(self.owner)
        self.agent = give(make_user("sec-agent", staff=True), "report_security_incident")
        self.security = give(make_user("security", staff=True), "report_security_incident", "request_restore")
        self.ops_auth = give(make_user("ops-auth", staff=True), "execute_bar", "authorise_restore")
        self.ops_exec = give(make_user("ops-exec", staff=True), "execute_bar", "execute_restore")
        for target, attr in ((ALERT, "alert"), (SECURITY_ALERT, "security_alert")):
            patcher = mock.patch(target)
            setattr(self, attr, patcher.start())
            self.addCleanup(patcher.stop)

    def report(self, **kw):
        values = dict(reported_by=self.owner, reason="stolen", channel="self_service")
        values.update(kw)
        with self.captureOnCommitCallbacks(execute=True):
            incident, created = incidents.report(self.line, **values)
        return incident, created

    def record_bar(self, incident, executor=None, before="active"):
        return incidents.record_bar_execution(incident, executor=executor or self.ops_exec,
                                              ticket_reference="OPS-BAR-1", status_before_bar=before)

    def barred(self):
        incident, _ = self.report()
        self.record_bar(incident)
        with self.captureOnCommitCallbacks(execute=True):
            return incidents.confirm_bar(incident, read=barred_read(self.line))


class ReportTests(IncidentTestBase):
    def test_owner_report_opens_incident_without_a_supplier_command(self):
        request = RequestFactory().post("/", REMOTE_ADDR="203.0.113.9", HTTP_USER_AGENT="Phone/1.0")
        incident, created = self.report(request=request)
        self.assertTrue(created)
        self.assertEqual(incident.status, I.REPORTED)
        self.assertEqual(incident.reported_sim_id, self.line.sim_id)
        self.assertEqual(incident.line_status_at_report, "active")
        self.assertEqual(incident.risk_signals["ip"], "203.0.113.9")
        # G9: REPORTED carries no command; the authorisation is an event.
        self.assertFalse(incident.commands.exists())
        authorised = incident.events.get(kind="bar_authorised")
        self.assertEqual(authorised.actor, self.owner)
        self.assertEqual(self.alert.call_count, 1)
        self.assertIn("Emergency bar needed", self.alert.call_args[0][2])

    def test_recording_the_bar_creates_the_work_item_authorised_by_the_reporter(self):
        incident, _ = self.report()
        incident = self.record_bar(incident)
        command = incident.commands.get()
        self.assertEqual((command.operation, command.status), ("SECURITY_BAR", C.SENT))
        self.assertEqual(command.authorised_by, self.owner)
        self.assertEqual(command.executed_by, self.ops_exec)
        self.assertEqual(incident.status_before_bar, "active")

    def test_bar_needs_what_auriga_showed_before_it(self):
        incident, _ = self.report()
        with self.assertRaises(IncidentError) as ctx:
            incidents.record_bar_execution(incident, executor=self.ops_exec, ticket_reference="OPS-1",
                                           status_before_bar="")
        self.assertEqual(ctx.exception.code, "STATUS_BEFORE_BAR_REQUIRED")

    def test_second_report_returns_the_open_incident(self):
        first, _ = self.report()
        second, created = self.report(reason="lost")
        self.assertFalse(created)
        self.assertEqual(first.pk, second.pk)
        self.assertEqual(LineSecurityIncident.objects.count(), 1)

    def test_someone_elses_line_is_not_found(self):
        stranger = make_user("stranger")
        with self.assertRaises(IncidentError) as ctx:
            incidents.report(self.line, reported_by=stranger, reason="lost", channel="self_service")
        self.assertEqual(ctx.exception.code, "LINE_NOT_FOUND")

    def test_daily_limit(self):
        with override_settings(SECURITY_REPORT_DAILY_LIMIT=1):
            self.report()
            other = make_line(self.owner, msisdn="447700900124")
            with self.assertRaises(IncidentError) as ctx:
                incidents.report(other, reported_by=self.owner, reason="lost", channel="self_service")
        self.assertEqual(ctx.exception.code, "REPORT_LIMIT_REACHED")
        self.assertEqual(ctx.exception.http_status, 429)
        self.assertIn("+44 207 164 6399", ctx.exception.message)

    def test_assisted_report_needs_permission(self):
        plain_staff = make_user("plain", staff=True)
        with self.assertRaises(IncidentError) as ctx:
            incidents.report(self.line, reported_by=plain_staff, reason="lost", channel="assisted")
        self.assertEqual(ctx.exception.code, "PERMISSION_DENIED")
        incident, created = self.report(reported_by=self.agent, channel="assisted")
        self.assertTrue(created)
        self.assertEqual(incident.report_channel, "assisted")

    def test_invalid_reason(self):
        with self.assertRaises(IncidentError) as ctx:
            incidents.report(self.line, reported_by=self.owner, reason="bored", channel="self_service")
        self.assertEqual(ctx.exception.code, "INVALID_REASON")

    def test_withdraw_only_before_the_bar_is_carried_out(self):
        incident, _ = self.report()
        incident = incidents.withdraw(incident, actor=self.agent, reason="Found it in the car")
        self.assertEqual(incident.status, I.CLOSED)
        self.assertFalse(incident.commands.exists())
        self.assertIsNone(line_lock.security_hold(self.line))

        incident, _ = self.report()
        self.record_bar(incident)
        with self.assertRaises(IncidentError) as ctx:
            incidents.withdraw(incident, actor=self.agent, reason="Found it")
        self.assertEqual(ctx.exception.code, "BAR_ALREADY_SENT")


@TEST_KEYS
class SelfReportSwitchTests(TestCase):
    """G1: urgent self-service is off by default; our team takes the report."""

    def test_self_report_is_off_by_default(self):
        owner = make_user("owner")
        line = make_line(owner)
        with self.assertRaises(IncidentError) as ctx:
            incidents.report(line, reported_by=owner, reason="stolen", channel="self_service")
        self.assertEqual((ctx.exception.code, ctx.exception.http_status), ("ASSISTED_ONLY", 403))
        self.assertIn("contact our team from another phone", ctx.exception.message)
        self.assertFalse(LineSecurityIncident.objects.exists())

    @mock.patch(ALERT)
    def test_assisted_report_still_works(self, _alert):
        owner = make_user("owner")
        line = make_line(owner)
        agent = give(make_user("agent", staff=True), "report_security_incident")
        incident, created = incidents.report(line, reported_by=agent, reason="stolen", channel="assisted")
        self.assertTrue(created)


class SessionReviewTests(IncidentTestBase):
    """G6: unusual sessions go to Security; the report is never dropped."""

    def test_ordinary_session_is_not_flagged(self):
        incident, _ = self.report()
        self.assertNotIn("session_review", incident.risk_signals)
        self.security_alert.assert_not_called()

    def test_recent_password_change_is_flagged_and_the_report_goes_ahead(self):
        AccountSecurityEvent.objects.create(user=self.owner, kind=AccountSecurityEvent.Kind.PASSWORD_CHANGED)
        incident, created = self.report()
        self.assertTrue(created)
        self.assertEqual(incident.risk_signals["session_review"], ["RECENT_PASSWORD_OR_EMAIL_CHANGE"])
        self.assertTrue(incident.events.filter(kind="session_review_flagged").exists())
        self.assertEqual(self.security_alert.call_count, 1)
        self.assertEqual(self.alert.call_count, 1)  # the bar alert still goes to Ops

    def test_new_login_is_flagged(self):
        request = RequestFactory().post("/")
        request.auth = Token.objects.create(user=self.owner)
        incident, _ = self.report(request=request)
        self.assertIn("NEW_SESSION", incident.risk_signals["session_review"])

    def test_old_login_is_not_flagged(self):
        token = Token.objects.create(user=self.owner)
        Token.objects.filter(pk=token.pk).update(created=timezone.now() - timedelta(days=3))
        request = RequestFactory().post("/")
        request.auth = Token.objects.get(pk=token.pk)
        incident, _ = self.report(request=request)
        self.assertNotIn("session_review", incident.risk_signals)

    def test_repeat_reports_are_flagged(self):
        self.report()
        other = make_line(self.owner, msisdn="447700900124")
        with self.captureOnCommitCallbacks(execute=True):
            second, _ = incidents.report(other, reported_by=self.owner, reason="lost", channel="self_service")
        self.assertIn("REPEAT_REPORTS", second.risk_signals["session_review"])

    def test_same_ip_reporting_other_accounts_is_flagged(self):
        request = RequestFactory().post("/", REMOTE_ADDR="198.51.100.7")
        self.report(request=request)
        someone = make_user("someone")
        their_line = make_line(someone, msisdn="447700900555")
        with self.captureOnCommitCallbacks(execute=True):
            incident, _ = incidents.report(their_line, reported_by=someone, reason="stolen",
                                           channel="self_service", request=request)
        self.assertIn("SAME_DEVICE_OTHER_ACCOUNTS", incident.risk_signals["session_review"])

    def test_account_under_review_is_flagged(self):
        case = open_case(owner=self.owner, line=make_line(self.owner, msisdn="447700900999"), to_type="esim")
        transition(case, S.HOLD_FRAUD, source=SYS)
        incident, _ = self.report()
        self.assertIn("ACCOUNT_UNDER_REVIEW", incident.risk_signals["session_review"])

    def test_assisted_reports_are_not_session_reviewed(self):
        AccountSecurityEvent.objects.create(user=self.owner, kind=AccountSecurityEvent.Kind.EMAIL_CHANGED)
        incident, _ = self.report(reported_by=self.agent, channel="assisted")
        self.assertNotIn("session_review", incident.risk_signals)


class FreezeTests(IncidentTestBase):
    def test_frozen_line_refuses_other_operations(self):
        self.report()
        with transaction.atomic(), self.assertRaises(line_lock.LineBusy) as ctx:
            line_lock.acquire(self.line, LineOperationLock.Operation.PLAN_CHANGE, "PC-1")
        self.assertEqual(ctx.exception.code, "LINE_SECURITY_HOLD")
        self.assertIn("+44 207 164 6399", ctx.exception.message)

    def test_replacement_is_still_allowed(self):
        self.report()
        with transaction.atomic():
            lock = line_lock.acquire(self.line, LineOperationLock.Operation.SIM_REPLACEMENT, "case-1")
        self.assertEqual(lock.operation, "sim_replacement")

    def test_verify_held_refuses_an_existing_holder(self):
        with transaction.atomic():
            line_lock.acquire(self.line, LineOperationLock.Operation.PLAN_CHANGE, "PC-1")
        self.report()
        with transaction.atomic(), self.assertRaises(line_lock.LineBusy) as ctx:
            line_lock.verify_held(self.line, LineOperationLock.Operation.PLAN_CHANGE, "PC-1")
        self.assertEqual(ctx.exception.code, "LINE_SECURITY_HOLD")

    def test_transfers_are_held_even_with_the_bypass_switch(self):
        incident, _ = self.report()
        with override_settings(LINE_LOCK_ENFORCE_ON_PORTS=False, LINE_LOCK_PORT_BYPASS_INCIDENT="INC-9"):
            with transaction.atomic():
                held = line_lock.blocking_lock(self.line)
        self.assertEqual(held.operation, line_lock.SECURITY_HOLD)
        self.assertEqual(held.reference, incident.reference)
        self.assertEqual(line_lock.busy_from_lock(held).code, "LINE_SECURITY_HOLD")

    def test_eligibility_shows_the_hold(self):
        from apps.sim_change.services import eligibility

        self.report()
        result = eligibility.assess(self.owner, self.line, read_supplier=False)
        self.assertIn("LINE_SECURITY_HOLD", result.blocked)


class PreemptionTests(IncidentTestBase):
    def test_open_type_change_goes_to_fraud_hold(self):
        case = open_case(owner=self.owner, line=self.line, to_type="esim")
        case = transition(case, S.ELIGIBILITY_PENDING, source=SYS)
        incident, _ = self.report()
        case.refresh_from_db()
        self.assertEqual(case.status, S.HOLD_FRAUD)
        self.assertTrue(incident.events.filter(kind="preempt_held").exists())
        self.assertIn("put on hold", " ".join(self.alert.call_args[0][3]))

    def test_case_already_at_the_network_is_alerted_not_moved(self):
        staff = Staff()
        case = open_case(owner=self.owner, line=self.line, to_type="esim")
        case = to_swap_in_progress(to_stock_reserved(case, staff), staff)
        self.assertEqual(case.status, S.SWAP_IN_PROGRESS)
        incident, _ = self.report()
        case.refresh_from_db()
        self.assertEqual(case.status, S.SWAP_IN_PROGRESS)
        self.assertTrue(incident.events.filter(kind="preempt_alerted").exists())
        self.assertIn("reconcile", " ".join(self.alert.call_args[0][3]))


class BarTests(IncidentTestBase):
    def test_bar_confirmed_only_by_a_fresh_read(self):
        incident = self.barred()
        self.assertEqual(incident.status, I.BARRED)
        self.assertIsNotNone(incident.barred_at)
        self.assertEqual(incident.commands.get().status, C.ACKNOWLEDGED)
        self.assertEqual(incident.supplier_status, "Suspended")
        # The read that proved it is kept as evidence.
        evidence = incident.bar_evidence
        self.assertTrue(evidence.accepted)
        self.assertTrue(evidence.sim_matches and evidence.subscriber_matches)
        self.assertEqual(evidence.subscriber_basis, "msisdn")
        self.assertTrue(incident.events.filter(kind="bar_confirmed", detail__evidence=evidence.reference).exists())

    def test_bar_needs_execute_permission(self):
        incident, _ = self.report()
        with self.assertRaises(IncidentError) as ctx:
            self.record_bar(incident, executor=self.agent)
        self.assertEqual(ctx.exception.code, "PERMISSION_DENIED")

    def test_bar_is_recorded_even_when_another_operation_holds_the_line(self):
        with transaction.atomic():
            line_lock.acquire(self.line, LineOperationLock.Operation.PLAN_CHANGE, "PC-1")
        incident = self.barred()
        self.assertEqual(incident.status, I.BARRED)

    def test_unclear_read_is_unconfirmed_and_never_retried_blindly(self):
        incident, _ = self.report()
        self.record_bar(incident)
        with self.captureOnCommitCallbacks(execute=True):
            incident = incidents.confirm_bar(incident, read=LineRead(ok=False, correlation_id="x",
                                                                     read_at=timezone.now(), sim_id=self.line.sim_id))
        self.assertEqual(incident.status, I.BAR_UNCONFIRMED)
        self.assertEqual(incident.commands.get().status, C.UNKNOWN)
        self.assertIn("NOT confirmed", self.alert.call_args[0][2])
        # Still active at the network: still unconfirmed, no new command.
        incident = incidents.confirm_bar(incident, read=active_read(self.line))
        self.assertEqual(incident.status, I.BAR_UNCONFIRMED)
        self.assertEqual(incident.commands.count(), 1)
        # A later read showing the bar settles it.
        incident = incidents.confirm_bar(incident, read=barred_read(self.line))
        self.assertEqual(incident.status, I.BARRED)
        self.assertEqual(incident.reads.count(), 3)  # every read kept

    def test_refused_bar_is_unconfirmed_then_reconciled_and_retried(self):
        incident, _ = self.report()
        self.record_bar(incident)
        with self.captureOnCommitCallbacks(execute=True):
            incident = incidents.record_bar_refusal(incident, executor=self.ops_exec, reason="Auriga error 500")
        self.assertEqual(incident.status, I.BAR_UNCONFIRMED)  # G4: no separate failed status
        self.assertTrue(incident.freezes_line)
        self.assertIn("REFUSED", self.alert.call_args[0][2])
        self.assertEqual(incident.commands.get().status, C.FAILED)
        # Reconcile before any retry.
        with self.assertRaises(IncidentError) as ctx:
            incidents.retry_bar(incident, actor=self.agent, reason="Network Ops fixed the account")
        self.assertEqual(ctx.exception.code, "RECONCILE_FIRST")
        incident = incidents.confirm_bar(incident, read=active_read(self.line))
        self.assertEqual(incident.status, I.BAR_UNCONFIRMED)
        incident = incidents.retry_bar(incident, actor=self.agent, reason="Network Ops fixed the account")
        self.assertEqual(incident.status, I.REPORTED)
        self.assertFalse(incident.commands.filter(status__in=IncidentCommand.OPEN_STATUSES).exists())
        # The new bar is authorised by whoever retried it.
        incident = self.record_bar(incident)
        latest = incident.commands.order_by("-created_at", "-id").first()
        self.assertEqual((latest.status, latest.authorised_by), (C.SENT, self.agent))
        self.assertEqual(incident.commands.count(), 2)

    def test_mismatched_number_is_not_a_bar(self):
        incident, _ = self.report()
        self.record_bar(incident)
        incident = incidents.confirm_bar(incident, read=barred_read(self.line, msisdn_matches=False))
        self.assertEqual(incident.status, I.BAR_UNCONFIRMED)
        self.assertIn("NUMBER_MISMATCH", incident.reads.get().problems)


class BarEvidenceTests(IncidentTestBase):
    """G5: BARRED needs the same SIM and subscriber, a fresh read, and a
    suspension that is ours."""

    def confirm(self, incident, read):
        with self.captureOnCommitCallbacks(execute=True):
            return incidents.confirm_bar(incident, read=read)

    def bar_pending(self, before="active"):
        incident, _ = self.report()
        return self.record_bar(incident, before=before)

    def test_a_different_sim_is_not_a_bar(self):
        incident = self.bar_pending()
        other = Sim.objects.create(iccid="8944000000000099999", type_of_sim="UICC")
        incident = self.confirm(incident, barred_read(self.line, sim_id=other.pk))
        self.assertEqual(incident.status, I.BAR_UNCONFIRMED)
        self.assertIn("SIM_MISMATCH", incident.reads.get().problems)

    def test_line_now_on_another_sim_is_not_a_bar(self):
        incident = self.bar_pending()
        other = Sim.objects.create(iccid="8944000000000088888", type_of_sim="UICC")
        Line.objects.filter(pk=self.line.pk).update(sim=other)
        self.line.refresh_from_db()
        incident = self.confirm(incident, barred_read(self.line))
        self.assertIn("SIM_MISMATCH", incident.reads.get().problems)

    def test_subscriber_id_must_match_when_we_hold_one(self):
        Line.objects.filter(pk=self.line.pk).update(supplier_subscriber_id="SUB-1")
        incident = self.bar_pending()
        incident = self.confirm(incident, barred_read(self.line, subscriber_id="SUB-2"))
        self.assertEqual(incident.status, I.BAR_UNCONFIRMED)
        self.assertIn("SUBSCRIBER_MISMATCH", incident.reads.get().problems)
        incident = self.confirm(incident, barred_read(self.line, subscriber_id="SUB-1"))
        self.assertEqual(incident.status, I.BARRED)
        self.assertEqual(incident.bar_evidence.subscriber_basis, "subscriber_id")

    def test_read_from_before_the_bar_or_too_old_is_not_fresh(self):
        incident = self.bar_pending()
        old = barred_read(self.line, read_at=timezone.now() - timedelta(minutes=30))
        incident = self.confirm(incident, old)
        self.assertEqual(incident.status, I.BAR_UNCONFIRMED)
        self.assertIn("READ_NOT_FRESH", incident.reads.get().problems)

    def test_older_read_never_overrides_a_newer_one(self):
        incident = self.bar_pending()
        newer = active_read(self.line)
        incident = self.confirm(incident, newer)
        older = barred_read(self.line, read_at=newer.read_at - timedelta(seconds=30))
        incident = self.confirm(incident, older)
        self.assertEqual(incident.status, I.BAR_UNCONFIRMED)
        self.assertTrue(incident.events.filter(kind="stale_read_ignored").exists())
        self.assertEqual(incident.reads.count(), 1)

    def test_suspended_before_the_report_is_not_our_bar(self):
        Line.objects.filter(pk=self.line.pk).update(status=Line.Status.SUSPENDED)
        self.line.refresh_from_db()
        incident = self.bar_pending()
        incident = self.confirm(incident, barred_read(self.line))
        self.assertEqual(incident.status, I.BAR_UNCONFIRMED)
        self.assertEqual(incident.reads.get().problems, ["SUSPENSION_NOT_PROVEN_OURS"])

    def test_suspended_in_auriga_before_the_bar_is_not_our_bar(self):
        for before in ("suspended", "unknown"):
            with self.subTest(before=before):
                incident = self.bar_pending(before=before)
                incident = self.confirm(incident, barred_read(self.line))
                self.assertEqual(incident.status, I.BAR_UNCONFIRMED)
                self.assertIn("SUSPENSION_NOT_PROVEN_OURS", incident.reads.first().problems)
                # Close it off for the next round.
                LineSecurityIncident.objects.filter(pk=incident.pk).update(status=I.CLOSED)

    def test_a_barred_status_proves_the_bar_even_if_suspended_before(self):
        incident = self.bar_pending(before="suspended")
        incident = self.confirm(incident, barred_read(self.line, supplier_status="Barred"))
        self.assertEqual(incident.status, I.BARRED)

    def test_second_person_confirms_from_auriga_evidence(self):
        incident = self.bar_pending(before="suspended")
        incident = self.confirm(incident, barred_read(self.line))
        self.assertEqual(incident.status, I.BAR_UNCONFIRMED)
        # Not the person who recorded the bar.
        with self.assertRaises(IncidentError) as ctx:
            incidents.confirm_bar_with_evidence(incident, actor=self.ops_exec, evidence_reference="AUR-77",
                                                reason="Security bar visible", read=barred_read(self.line))
        self.assertEqual(ctx.exception.code, "SAME_PERSON")
        # A read that isn't a bar still isn't accepted.
        incident = incidents.confirm_bar_with_evidence(incident, actor=self.ops_auth, evidence_reference="AUR-77",
                                                       reason="Security bar visible", read=active_read(self.line))
        self.assertEqual(incident.status, I.BAR_UNCONFIRMED)
        with self.captureOnCommitCallbacks(execute=True):
            incident = incidents.confirm_bar_with_evidence(incident, actor=self.ops_auth, evidence_reference="AUR-77",
                                                           reason="Security bar visible", read=barred_read(self.line))
        self.assertEqual(incident.status, I.BARRED)
        event = incident.events.get(kind="bar_confirmed_with_evidence")
        self.assertEqual((event.actor, event.detail["auriga_evidence"]), (self.ops_auth, "AUR-77"))

    def test_reads_are_append_only(self):
        incident = self.bar_pending()
        incident = self.confirm(incident, barred_read(self.line))
        read = IncidentSupplierRead.objects.get()
        with self.assertRaises(ValueError):
            read.save()
        with self.assertRaises(ValueError):
            read.delete()


class RestoreTests(IncidentTestBase):
    def request(self, incident, **kw):
        values = dict(actor=self.security, method="supervised_support", policy_version="SEC-1",
                      external_reference="CALL-42", account_recovered=True, reason="SIM found at home")
        values.update(kw)
        return incidents.request_restore(incident, **values)

    def test_restore_is_off_by_default(self):
        incident = self.barred()
        with self.assertRaises(IncidentError) as ctx:
            self.request(incident)
        self.assertEqual(ctx.exception.code, "RESTORE_DISABLED")

    @RESTORE_ON
    def test_three_people_and_a_fresh_read(self):
        incident = self.barred()
        incident = self.request(incident)
        self.assertEqual(incident.status, I.RESTORE_PENDING)

        give(self.security, "authorise_restore")
        with self.assertRaises(IncidentError) as ctx:
            incidents.authorise_restore(incident, authoriser=self.security)
        self.assertEqual(ctx.exception.code, "SAME_PERSON")
        incidents.authorise_restore(incident, authoriser=self.ops_auth)

        give(self.ops_auth, "execute_restore")
        with self.assertRaises(IncidentError) as ctx:
            incidents.record_restore_execution(incident, executor=self.ops_auth, ticket_reference="OPS-R")
        self.assertEqual(ctx.exception.code, "SAME_PERSON")
        incidents.record_restore_execution(incident, executor=self.ops_exec, ticket_reference="OPS-R")

        # A read that isn't active leaves it frozen.
        with self.captureOnCommitCallbacks(execute=True):
            incident = incidents.confirm_restore(incident, read=barred_read(self.line))
        self.assertEqual(incident.status, I.RESTORE_PENDING)
        self.assertIsNotNone(line_lock.security_hold(self.line))

        incident = incidents.confirm_restore(incident, read=active_read(self.line))
        self.assertEqual(incident.status, I.RESTORED)
        self.assertTrue(incident.restore_evidence.accepted)
        self.assertIsNone(line_lock.security_hold(self.line))
        self.assertTrue(incidents.may_restore(self.line))
        with transaction.atomic():
            line_lock.acquire(self.line, LineOperationLock.Operation.PLAN_CHANGE, "PC-2")

    @RESTORE_ON
    def test_restore_read_must_be_of_the_right_sim(self):
        incident = self.request(self.barred())
        incidents.authorise_restore(incident, authoriser=self.ops_auth)
        incidents.record_restore_execution(incident, executor=self.ops_exec, ticket_reference="OPS-R")
        other = Sim.objects.create(iccid="8944000000000077777", type_of_sim="UICC")
        with self.captureOnCommitCallbacks(execute=True):
            incident = incidents.confirm_restore(incident, read=active_read(self.line, sim_id=other.pk))
        self.assertEqual(incident.status, I.RESTORE_PENDING)
        self.assertIn("SIM_MISMATCH", incident.reads.filter(purpose="restore").get().problems)

    @RESTORE_ON
    def test_account_must_be_recovered_and_step_up_recorded(self):
        incident = self.barred()
        with self.assertRaises(IncidentError) as ctx:
            self.request(incident, account_recovered=False)
        self.assertEqual(ctx.exception.code, "ACCOUNT_NOT_RECOVERED")
        with self.assertRaises(IncidentError) as ctx:
            self.request(incident, external_reference="")
        self.assertEqual(ctx.exception.code, "STEP_UP_REQUIRED")

    @RESTORE_ON
    def test_stale_step_up_cannot_be_authorised(self):
        incident = self.request(self.barred())
        incident.restore_step_up["verified_at"] = (timezone.now() - timedelta(hours=2)).isoformat()
        incident.save(update_fields=["restore_step_up"])
        with self.assertRaises(IncidentError) as ctx:
            incidents.authorise_restore(incident, authoriser=self.ops_auth)
        self.assertEqual(ctx.exception.code, "STEP_UP_EXPIRED")

    @RESTORE_ON
    def test_cancel_restore_keeps_the_bar(self):
        incident = self.request(self.barred())
        incidents.authorise_restore(incident, authoriser=self.ops_auth)
        incident = incidents.cancel_restore(incident, actor=self.security, reason="Customer unsure")
        self.assertEqual(incident.status, I.BARRED)
        self.assertFalse(incident.commands.filter(status__in=IncidentCommand.OPEN_STATUSES).exists())

    @RESTORE_ON
    def test_only_a_confirmed_bar_can_be_restored(self):
        incident, _ = self.report()
        with self.assertRaises(IncidentError) as ctx:
            self.request(incident)
        self.assertEqual(ctx.exception.code, "RESTORE_NOT_ALLOWED")


class MayRestoreTests(IncidentTestBase):
    def test_frozen_line_may_not_be_reactivated(self):
        self.assertTrue(incidents.may_restore(self.line))
        self.report()
        self.assertEqual(incidents.restore_blockers(self.line), ["LINE_SECURITY_HOLD"])

    def test_retired_sim_may_not_be_reactivated(self):
        Sim.objects.filter(pk=self.line.sim_id).update(inventory=Sim.Inventory.RETIRED)
        self.line.refresh_from_db()
        self.assertIn("SIM_RETIRED", incidents.restore_blockers(self.line))


class ReplacementHookTests(IncidentTestBase):
    def test_bound_replacement_marks_swapped_and_keeps_the_freeze(self):
        self.line = make_line(self.owner, esim=True, msisdn="447700900777")
        incident = self.barred()
        staff = Staff()
        case = open_case(owner=self.owner, line=self.line, to_type="esim", kind="REPLACEMENT", reason="stolen")
        case = to_stock_reserved(case, staff)
        case = to_swap_in_progress(case, staff)
        transition(case, S.SUPPLIER_BINDING_CONFIRMED, source=POLL, evidence=make_evidence(case))
        incident.refresh_from_db()
        self.assertEqual(incident.status, I.SWAPPED)
        self.assertEqual(incident.replacement_case_id, case.pk)
        self.assertIsNotNone(line_lock.security_hold(self.line))  # never lifts the bar
        self.assertFalse(incidents.may_restore(self.line))
        self.assertEqual(SimTypeChangeCase.objects.get(pk=case.pk).status, S.SUPPLIER_BINDING_CONFIRMED)
