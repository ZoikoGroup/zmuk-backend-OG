"""Customer emails for lost / stolen reports and replacement cases (CT-004 step 8)."""

from unittest import mock

from django.contrib.auth.models import Permission
from django.core import mail
from django.test import TestCase, override_settings
from django.utils import timezone

from apps.sim_change.services import incidents, notifications
from apps.sim_change.services.presenter import INCIDENT_COPY
from apps.sim_change.services.supplier import LineRead
from apps.sim_change.services.transitions import open_case, transition

from .helpers import POLL, SYS, TEST_KEYS, S, Staff, make_evidence, make_line, make_user, to_stock_reserved, \
    to_swap_in_progress

ALERT = "core.notify.notify_team_of_security_incident"
SELF_REPORT_ON = override_settings(SIM_SECURITY_SELF_REPORT_ENABLED=True)


def read(line, status="Suspended", active=False):
    return LineRead(ok=True, supplier_status=status, active=active, msisdn_matches=True,
                    read_at=timezone.now(), correlation_id="rd-1", sim_id=line.sim_id)


def staff(name, *codenames):
    user = make_user(name, staff=True)
    user.user_permissions.add(*Permission.objects.filter(codename__in=codenames))
    return type(user).objects.get(pk=user.pk)


@TEST_KEYS
@SELF_REPORT_ON
class IncidentEmailTests(TestCase):
    def setUp(self):
        self.owner = make_user("owner")
        self.line = make_line(self.owner)
        self.ops = staff("ops", "execute_bar", "execute_restore")
        patcher = mock.patch(ALERT)
        patcher.start()
        self.addCleanup(patcher.stop)

    def report(self):
        with self.captureOnCommitCallbacks(execute=True):
            return incidents.report(self.line, reported_by=self.owner, reason="lost", channel="self_service")[0]

    def test_report_email_uses_the_pending_copy(self):
        incident = self.report()
        self.assertEqual(len(mail.outbox), 1)
        email = mail.outbox[0]
        self.assertEqual(email.to, ["owner@example.com"])
        self.assertEqual(email.subject, "We've received your lost or stolen SIM report")
        self.assertIn("haven’t yet confirmed that your mobile service is barred", email.body)
        self.assertIn("use the contact options below", email.body)
        self.assertIn("+44 207 164 6399", email.body)
        self.assertIn("staffed only during the hours shown", email.body)  # no after-hours route approved yet
        self.assertIn(incident.reference, email.body)
        self.assertNotIn("447700900123", email.body)  # masked number only
        self.assertTrue(incident.events.filter(kind="notification_sent", detail__notice="reported").exists())

    def test_confirmed_bar_email_has_the_network_time_and_billing_note(self):
        incident = self.report()
        incidents.record_bar_execution(incident, executor=self.ops, ticket_reference="OPS-1",
                                       status_before_bar="active")
        with self.captureOnCommitCallbacks(execute=True):
            incident = incidents.confirm_bar(incident, read=read(self.line))
        email = mail.outbox[-1]
        self.assertEqual(email.subject, "Your mobile service has been barred")
        self.assertIn("The network confirmed this at " + timezone.localtime(incident.barred_at).strftime("%d %B %Y"),
                      email.body)
        self.assertIn(INCIDENT_COPY["billing"], email.body)

    def test_unconfirmed_bar_sends_nothing_to_the_customer(self):
        incident = self.report()
        incidents.record_bar_execution(incident, executor=self.ops, ticket_reference="OPS-1",
                                       status_before_bar="active")
        with self.captureOnCommitCallbacks(execute=True):
            incidents.confirm_bar(incident, read=LineRead(ok=False))
        self.assertEqual(len(mail.outbox), 1)  # only the "received" email

    @override_settings(SIM_SECURITY_RESTORE_ENABLED=True)
    def test_restored_email(self):
        incident = self.report()
        incidents.record_bar_execution(incident, executor=self.ops, ticket_reference="OPS-1",
                                       status_before_bar="active")
        incident = incidents.confirm_bar(incident, read=read(self.line))
        security = staff("security", "request_restore")
        incidents.request_restore(incident, actor=security, method="supervised_support", policy_version="S1",
                                  external_reference="CALL-1", account_recovered=True, reason="SIM found")
        incidents.authorise_restore(incident, authoriser=staff("auth", "authorise_restore"))
        incidents.record_restore_execution(incident, executor=self.ops, ticket_reference="OPS-R")
        with self.captureOnCommitCallbacks(execute=True):
            incidents.confirm_restore(incident, read=read(self.line, status="Active", active=True))
        self.assertEqual(mail.outbox[-1].subject, "Your mobile service has been restored")

    def test_missing_email_is_recorded_not_raised(self):
        self.owner.email = ""
        self.owner.save(update_fields=["email"])
        # The email change is an unusual-session signal (G6): its Security alert is tested elsewhere.
        with mock.patch("core.notify.notify_security_of_unusual_session"):
            incident = self.report()
        self.assertEqual(len(mail.outbox), 0)
        event = incident.events.get(kind="notification_failed")
        self.assertEqual(event.detail["reason"], "no email")


@TEST_KEYS
@SELF_REPORT_ON
class ReplacementEmailTests(TestCase):
    def setUp(self):
        self.owner = make_user("owner")
        patcher = mock.patch(ALERT)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_received_email_uses_replacement_wording(self):
        case = open_case(owner=self.owner, line=make_line(self.owner), to_type="psim", kind="REPLACEMENT",
                         reason="damaged")
        transition(case, S.ELIGIBILITY_PENDING, source=SYS)
        case = transition(case, S.VERIFY_REQUIRED, source=SYS)
        notifications.send(case.pk, S.VERIFY_REQUIRED)
        email = mail.outbox[-1]
        self.assertEqual(email.subject, "We've received your replacement SIM request")
        self.assertIn("replacement SIM request. Track progress in MyZoiko.", email.body)
        self.assertNotIn("current SIM remains in use", email.body)

    def test_lost_stolen_swap_email_says_service_is_still_barred(self):
        line = make_line(self.owner, esim=True)
        ops = staff("ops", "execute_bar")
        incident, _ = incidents.report(line, reported_by=self.owner, reason="stolen", channel="self_service")
        incidents.record_bar_execution(incident, executor=ops, ticket_reference="OPS-1",
                                       status_before_bar="active")
        incidents.confirm_bar(incident, read=read(line))
        staff_people = Staff()
        case = open_case(owner=self.owner, line=line, to_type="esim", kind="REPLACEMENT", reason="stolen")
        case = to_swap_in_progress(to_stock_reserved(case, staff_people), staff_people)
        case = transition(case, S.SUPPLIER_BINDING_CONFIRMED, source=POLL, evidence=make_evidence(case))
        mail.outbox.clear()
        notifications.send(case.pk, S.SUPPLIER_BINDING_CONFIRMED)
        email = mail.outbox[-1]
        self.assertEqual(email.subject, "Your number has moved to your replacement SIM")
        self.assertIn("Your service stays barred after a lost or stolen report", email.body)

    def test_type_change_emails_are_unchanged(self):
        case = open_case(owner=self.owner, line=make_line(self.owner), to_type="esim")
        transition(case, S.ELIGIBILITY_PENDING, source=SYS)
        case = transition(case, S.VERIFY_REQUIRED, source=SYS)
        notifications.send(case.pk, S.VERIFY_REQUIRED)
        self.assertEqual(mail.outbox[-1].subject, "We've received your SIM change request")
