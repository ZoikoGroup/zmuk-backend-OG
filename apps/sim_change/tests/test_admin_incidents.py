"""Staff work queue for lost / stolen incidents and assisted replacements (CT-004 step 7)."""

from unittest import mock

from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.sim_change.models import LineSecurityIncident, SimTypeChangeCase
from apps.sim_change.services import incidents
from apps.sim_change.services.supplier import LineRead

from .helpers import TEST_KEYS, make_line, make_user
from .test_operations import AGENT, AUTHORISER, EXECUTOR, FRAUD, QA, staff_user

I = LineSecurityIncident.Status
READ = "apps.sim_change.services.supplier.read_line"
ALERT = "core.notify.notify_team_of_security_incident"


def read(line, status="Suspended", active=False):
    return LineRead(ok=True, supplier_status=status, active=active, msisdn_matches=True,
                    read_at=timezone.now(), correlation_id="rd-1", sim_id=line.sim_id)


@TEST_KEYS
class IncidentAdminTests(TestCase):
    def setUp(self):
        self.owner = make_user("owner")
        self.line = make_line(self.owner)
        self.agent = staff_user("agent", AGENT)
        self.fraud = staff_user("fraud", FRAUD)
        self.authoriser = staff_user("authoriser", AUTHORISER)
        self.executor = staff_user("executor", EXECUTOR)
        self.qa = staff_user("qa", QA)
        patcher = mock.patch(ALERT)
        patcher.start()
        self.addCleanup(patcher.stop)

    def client_for(self, user):
        client = Client()
        client.force_login(user)
        return client

    def page(self, incident):
        return reverse("admin:sim_change_linesecurityincident_change", args=[incident.pk])

    def action(self, incident, key):
        return reverse("admin:sim_change_incident_action", args=[incident.uuid, key])

    def reported(self):
        return incidents.report(self.line, reported_by=self.agent, reason="stolen", channel="assisted")[0]

    def barred(self):
        incident = self.reported()
        incidents.record_bar_execution(incident, executor=self.executor, ticket_reference="OPS-1",
                                       status_before_bar="active")
        return incidents.confirm_bar(incident, read=read(self.line))

    # ── assisted report ──

    def test_agent_reports_for_a_customer_by_number(self):
        url = reverse("admin:sim_change_incident_report")
        self.assertEqual(self.client_for(self.qa).get(url).status_code, 403)
        response = self.client_for(self.agent).post(url, {
            "line": "07700 900123", "reason": "lost", "id_check_reference": "ID-PROC-2 / CALL-77",
        })
        incident = LineSecurityIncident.objects.get()
        self.assertRedirects(response, self.page(incident), fetch_redirect_response=False)
        self.assertEqual((incident.report_channel, incident.reported_by, incident.status),
                         ("assisted", self.agent, I.REPORTED))
        self.assertIn("ID-PROC-2", incident.events.get(kind="reported").reason)

    def test_report_needs_the_id_check_reference(self):
        response = self.client_for(self.agent).post(reverse("admin:sim_change_incident_report"),
                                                    {"line": str(self.line.uuid), "reason": "lost"})
        self.assertEqual(response.status_code, 200)
        self.assertFalse(LineSecurityIncident.objects.exists())

    def test_changelist_shows_report_button_by_role(self):
        url = reverse("admin:sim_change_linesecurityincident_changelist")
        self.assertContains(self.client_for(self.agent).get(url), "Report lost / stolen SIM (assisted)")
        self.assertNotContains(self.client_for(self.qa).get(url), "Report lost / stolen SIM (assisted)")

    # ── bar ──

    def test_bar_buttons_follow_the_role_and_the_status(self):
        incident = self.reported()
        self.assertContains(self.client_for(self.executor).get(self.page(incident)), "Record bar carried out in Auriga")
        qa_page = self.client_for(self.qa).get(self.page(incident))
        self.assertEqual(qa_page.status_code, 200)
        self.assertNotContains(qa_page, "Record bar carried out in Auriga")
        self.assertEqual(self.client_for(self.qa).get(self.action(incident, "record_bar")).status_code, 403)

    def test_record_then_confirm_bar_through_admin(self):
        incident = self.reported()
        client = self.client_for(self.executor)
        client.post(self.action(incident, "record_bar"), {"ticket_reference": "OPS-9", "status_before_bar": "active"})
        incident.refresh_from_db()
        self.assertEqual(incident.status, I.BAR_PENDING)
        with mock.patch(READ, return_value=read(self.line)):
            client.post(self.action(incident, "confirm_bar"), {"confirm": "on"})
        incident.refresh_from_db()
        self.assertEqual(incident.status, I.BARRED)

    def test_refused_bar_through_admin_is_unconfirmed(self):
        incident = self.reported()
        client = self.client_for(self.executor)
        client.post(self.action(incident, "record_bar"), {"ticket_reference": "OPS-9", "status_before_bar": "active"})
        client.post(self.action(incident, "bar_refused"), {"reason": "Auriga returned an error"})
        incident.refresh_from_db()
        self.assertEqual(incident.status, I.BAR_UNCONFIRMED)
        self.assertTrue(incident.events.filter(kind="bar_refused").exists())

    def test_suspended_line_bar_confirmed_by_a_second_person_from_evidence(self):
        incident = self.reported()
        self.client_for(self.executor).post(self.action(incident, "record_bar"),
                                            {"ticket_reference": "OPS-9", "status_before_bar": "suspended"})
        with mock.patch(READ, return_value=read(self.line)):
            self.client_for(self.executor).post(self.action(incident, "confirm_bar"), {"confirm": "on"})
        incident.refresh_from_db()
        self.assertEqual(incident.status, I.BAR_UNCONFIRMED)
        # The person who recorded the bar can't confirm it this way.
        with mock.patch(READ, return_value=read(self.line)):
            response = self.client_for(self.executor).post(self.action(incident, "confirm_bar_evidence"), {
                "evidence_reference": "AUR-1", "reason": "Security bar shown in Auriga"})
        self.assertContains(response, "SAME_PERSON")
        with mock.patch(READ, return_value=read(self.line)):
            self.client_for(self.authoriser).post(self.action(incident, "confirm_bar_evidence"), {
                "evidence_reference": "AUR-1", "reason": "Security bar shown in Auriga"})
        incident.refresh_from_db()
        self.assertEqual(incident.status, I.BARRED)

    def test_page_shows_supplier_reads(self):
        incident = self.barred()
        page = self.client_for(self.executor).get(self.page(incident))
        self.assertIn("supplier reads (evidence)", page.content.decode().lower())

    def test_unavailable_step_redirects_with_warning(self):
        incident = self.barred()
        response = self.client_for(self.executor).get(self.action(incident, "record_bar"))
        self.assertRedirects(response, self.page(incident), fetch_redirect_response=False)

    # ── restore ──

    def test_restore_button_hidden_while_restores_are_off(self):
        incident = self.barred()
        self.assertNotContains(self.client_for(self.fraud).get(self.page(incident)), "Restore: request")

    @override_settings(SIM_SECURITY_RESTORE_ENABLED=True)
    def test_three_people_restore_through_admin(self):
        incident = self.barred()
        self.client_for(self.fraud).post(self.action(incident, "request_restore"), {
            "method": "supervised_support", "policy_version": "SEC-1", "external_reference": "CALL-1",
            "account_recovered": "on", "reason": "SIM found",
        })
        incident.refresh_from_db()
        self.assertEqual(incident.status, I.RESTORE_PENDING)
        self.client_for(self.authoriser).post(self.action(incident, "authorise_restore"), {"confirm": "on"})
        # The authoriser is also allowed to record bars, but never to execute their own restore.
        self.assertEqual(self.client_for(self.authoriser).get(self.action(incident, "execute_restore")).status_code,
                         403)
        self.client_for(self.executor).post(self.action(incident, "execute_restore"), {"ticket_reference": "OPS-R"})
        with mock.patch(READ, return_value=read(self.line, status="Active", active=True)):
            self.client_for(self.executor).post(self.action(incident, "confirm_restore"), {"confirm": "on"})
        incident.refresh_from_db()
        self.assertEqual(incident.status, I.RESTORED)

    @override_settings(SIM_SECURITY_RESTORE_ENABLED=True)
    def test_requester_with_both_roles_still_cannot_authorise(self):
        both = staff_user("both", FRAUD, AUTHORISER)
        incident = self.barred()
        client = self.client_for(both)
        client.post(self.action(incident, "request_restore"), {
            "method": "supervised_support", "policy_version": "SEC-1", "external_reference": "CALL-1",
            "account_recovered": "on", "reason": "SIM found",
        })
        response = client.post(self.action(incident, "authorise_restore"), {"confirm": "on"})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "SAME_PERSON")
        self.assertFalse(incident.commands.filter(operation="SECURITY_RESTORE").exists())

    # ── assisted replacement ──

    def test_barred_incident_links_to_assisted_replacement(self):
        incident = self.barred()
        page = self.client_for(self.agent).get(self.page(incident))
        self.assertContains(page, "Open replacement SIM for the customer")
        self.assertContains(page, f"line={self.line.uuid}&amp;reason=stolen")

    def test_agent_opens_lost_stolen_replacement(self):
        self.barred()
        url = reverse("admin:sim_change_assisted_replacement")
        self.assertEqual(self.client_for(self.qa).get(url).status_code, 403)
        with mock.patch(READ, return_value=read(self.line)):
            response = self.client_for(self.agent).post(url, {
                "line": str(self.line.uuid), "reason": "stolen", "note": "Customer called, ID procedure passed",
                "line1": "1 High Street", "town": "London", "postcode": "SW1A 1AA",
            })
        case = SimTypeChangeCase.objects.get(case_kind="REPLACEMENT")
        self.assertRedirects(response, reverse("admin:sim_change_simtypechangecase_change", args=[case.pk]),
                             fetch_redirect_response=False)
        self.assertEqual(case.replacement_reason, "stolen")

    def test_assisted_replacement_shows_address_errors(self):
        with mock.patch(READ, return_value=read(self.line, status="Active", active=True)):
            response = self.client_for(self.agent).post(reverse("admin:sim_change_assisted_replacement"), {
                "line": str(self.line.uuid), "reason": "damaged", "note": "Card cracked",
            })
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "INVALID_ADDRESS")
        self.assertFalse(SimTypeChangeCase.objects.exists())

    def test_assisted_replacement_refused_on_a_bar_not_yet_confirmed(self):
        self.reported()
        with mock.patch(READ, return_value=read(self.line)):
            response = self.client_for(self.agent).post(reverse("admin:sim_change_assisted_replacement"), {
                "line": str(self.line.uuid), "reason": "stolen", "note": "Customer called",
                "line1": "1 High Street", "town": "London", "postcode": "SW1A 1AA",
            })
        self.assertContains(response, "BAR_NOT_CONFIRMED")

    def test_incident_queue_filter(self):
        waiting = self.reported()
        self.line = make_line(self.owner, msisdn="447700900456")
        done = self.barred()
        url = reverse("admin:sim_change_linesecurityincident_changelist") + "?queue=record_bar"
        response = self.client_for(self.executor).get(url)
        self.assertContains(response, waiting.reference)
        self.assertNotContains(response, done.reference)
