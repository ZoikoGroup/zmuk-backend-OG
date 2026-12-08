"""Lost / stolen SIM incident: report, freeze, pre-emption, bar, restore,
may_restore (CT-004 v1.1 Q2/Q5, V1.2 §2–§4)."""

from datetime import timedelta
from unittest import mock

from django.contrib.auth.models import Permission
from django.db import transaction
from django.test import RequestFactory, TestCase, override_settings
from django.utils import timezone

from apps.sim_change.models import (
    IncidentCommand, LineOperationLock, LineSecurityIncident, SimTypeChangeCase,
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
RESTORE_ON = override_settings(SIM_SECURITY_RESTORE_ENABLED=True)


def give(user, *codenames):
    user.user_permissions.add(*Permission.objects.filter(content_type__app_label="sim_change",
                                                         codename__in=codenames))
    # Clear Django's per-object permission cache.
    for attr in ("_perm_cache", "_user_perm_cache"):
        if hasattr(user, attr):
            delattr(user, attr)
    return user


def barred_read(**overrides):
    values = dict(ok=True, supplier_status="Suspended", active=False, msisdn_matches=True,
                  read_at=timezone.now(), correlation_id="rd-1")
    values.update(overrides)
    return LineRead(**values)


def active_read(**overrides):
    return barred_read(supplier_status="Active", active=True, **overrides)


@TEST_KEYS
class IncidentTestBase(TestCase):
    def setUp(self):
        self.owner = make_user("owner")
        self.line = make_line(self.owner)
        self.agent = give(make_user("sec-agent", staff=True), "report_security_incident")
        self.security = give(make_user("security", staff=True), "report_security_incident", "request_restore")
        self.ops_auth = give(make_user("ops-auth", staff=True), "execute_bar", "authorise_restore")
        self.ops_exec = give(make_user("ops-exec", staff=True), "execute_bar", "execute_restore")
        patcher = mock.patch(ALERT)
        self.alert = patcher.start()
        self.addCleanup(patcher.stop)

    def report(self, **kw):
        values = dict(reported_by=self.owner, reason="stolen", channel="self_service")
        values.update(kw)
        with self.captureOnCommitCallbacks(execute=True):
            incident, created = incidents.report(self.line, **values)
        return incident, created

    def barred(self):
        incident, _ = self.report()
        incidents.record_bar_execution(incident, executor=self.ops_exec, ticket_reference="OPS-BAR-1")
        with self.captureOnCommitCallbacks(execute=True):
            return incidents.confirm_bar(incident, read=barred_read())


class ReportTests(IncidentTestBase):
    def test_owner_report_opens_incident_and_bar_work_item(self):
        request = RequestFactory().post("/", REMOTE_ADDR="203.0.113.9", HTTP_USER_AGENT="Phone/1.0")
        incident, created = self.report(request=request)
        self.assertTrue(created)
        self.assertEqual(incident.status, I.REPORTED)
        self.assertEqual(incident.reported_sim_id, self.line.sim_id)
        self.assertEqual(incident.risk_signals["ip"], "203.0.113.9")
        command = incident.commands.get()
        self.assertEqual((command.operation, command.status), ("SECURITY_BAR", C.PENDING))
        self.assertEqual(command.authorised_by, self.owner)  # the report authorises the bar
        self.assertEqual(self.alert.call_count, 1)
        self.assertIn("Emergency bar needed", self.alert.call_args[0][2])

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

    def test_withdraw_only_before_the_bar_is_sent(self):
        incident, _ = self.report()
        incident = incidents.withdraw(incident, actor=self.agent, reason="Found it in the car")
        self.assertEqual(incident.status, I.CLOSED)
        self.assertEqual(incident.commands.get().status, C.CANCELLED)
        self.assertIsNone(line_lock.security_hold(self.line))

        incident, _ = self.report()
        incidents.record_bar_execution(incident, executor=self.ops_exec, ticket_reference="OPS-1")
        with self.assertRaises(IncidentError) as ctx:
            incidents.withdraw(incident, actor=self.agent, reason="Found it")
        self.assertEqual(ctx.exception.code, "BAR_ALREADY_SENT")


class FreezeTests(IncidentTestBase):
    def test_frozen_line_refuses_other_operations(self):
        self.report()
        with transaction.atomic(), self.assertRaises(line_lock.LineBusy) as ctx:
            line_lock.acquire(self.line, LineOperationLock.Operation.PLAN_CHANGE, "PC-1")
        self.assertEqual(ctx.exception.code, "LINE_SECURITY_HOLD")
        self.assertIn("020 7164 6399", ctx.exception.message)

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

    def test_bar_needs_execute_permission(self):
        incident, _ = self.report()
        with self.assertRaises(IncidentError) as ctx:
            incidents.record_bar_execution(incident, executor=self.agent, ticket_reference="OPS-1")
        self.assertEqual(ctx.exception.code, "PERMISSION_DENIED")

    def test_bar_is_recorded_even_when_another_operation_holds_the_line(self):
        with transaction.atomic():
            line_lock.acquire(self.line, LineOperationLock.Operation.PLAN_CHANGE, "PC-1")
        incident = self.barred()
        self.assertEqual(incident.status, I.BARRED)

    def test_unclear_read_is_unconfirmed_and_never_retried_blindly(self):
        incident, _ = self.report()
        incidents.record_bar_execution(incident, executor=self.ops_exec, ticket_reference="OPS-1")
        with self.captureOnCommitCallbacks(execute=True):
            incident = incidents.confirm_bar(incident, read=LineRead(ok=False, correlation_id="x"))
        self.assertEqual(incident.status, I.BAR_UNCONFIRMED)
        self.assertEqual(incident.commands.get().status, C.UNKNOWN)
        self.assertIn("NOT confirmed", self.alert.call_args[0][2])
        # Still active at the network: still unconfirmed, no new command.
        incident = incidents.confirm_bar(incident, read=active_read())
        self.assertEqual(incident.status, I.BAR_UNCONFIRMED)
        self.assertEqual(incident.commands.count(), 1)
        # A later read showing the bar settles it.
        incident = incidents.confirm_bar(incident, read=barred_read())
        self.assertEqual(incident.status, I.BARRED)

    def test_rejected_bar_then_staffed_retry(self):
        incident, _ = self.report()
        incidents.record_bar_execution(incident, executor=self.ops_exec, ticket_reference="OPS-1")
        incident = incidents.record_bar_failure(incident, executor=self.ops_exec, reason="Auriga error 500")
        self.assertEqual(incident.status, I.BAR_FAILED)
        self.assertTrue(incident.freezes_line)
        incident = incidents.retry_bar(incident, actor=self.agent, reason="Network Ops fixed the account")
        self.assertEqual(incident.status, I.REPORTED)
        self.assertEqual(incident.commands.filter(status=C.PENDING).count(), 1)
        self.assertEqual(incident.commands.filter(status=C.FAILED).count(), 1)

    def test_mismatched_number_is_not_a_bar(self):
        incident, _ = self.report()
        incidents.record_bar_execution(incident, executor=self.ops_exec, ticket_reference="OPS-1")
        incident = incidents.confirm_bar(incident, read=barred_read(msisdn_matches=False))
        self.assertEqual(incident.status, I.BAR_UNCONFIRMED)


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
            incident = incidents.confirm_restore(incident, read=barred_read())
        self.assertEqual(incident.status, I.RESTORE_PENDING)
        self.assertIsNotNone(line_lock.security_hold(self.line))

        incident = incidents.confirm_restore(incident, read=active_read())
        self.assertEqual(incident.status, I.RESTORED)
        self.assertIsNone(line_lock.security_hold(self.line))
        self.assertTrue(incidents.may_restore(self.line))
        with transaction.atomic():
            line_lock.acquire(self.line, LineOperationLock.Operation.PLAN_CHANGE, "PC-2")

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
