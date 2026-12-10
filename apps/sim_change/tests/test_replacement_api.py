"""Customer API for lost / stolen reports and Replace this SIM (CT-004 step 6)."""

from unittest import mock

from django.conf import settings
from django.contrib.auth.models import Permission
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from apps.sim_change.models import LineSecurityIncident
from apps.sim_change.services import incidents, presenter, quote
from apps.sim_change.services.supplier import LineRead
from apps.sim_change.services.transitions import open_case

from .helpers import TEST_KEYS, make_line, make_user

READ = "apps.sim_change.services.supplier.read_line"
ALERT = "core.notify.notify_team_of_security_incident"
ON = override_settings(SIM_REPLACEMENT_MODE="on")
SELF_REPORT_ON = override_settings(SIM_SECURITY_SELF_REPORT_ENABLED=True)
ESIM_DEVICE = dict.fromkeys(quote.ESIM_DEVICE_CHECKS, True)


def read(status="Active", active=True, ok=True, sim_id=None):
    return LineRead(ok=ok, supplier_status=status, active=active, msisdn_matches=True,
                    read_at=timezone.now(), correlation_id="rd-1", sim_id=sim_id)


@TEST_KEYS
class ApiTestBase(TestCase):
    def setUp(self):
        cache.clear()  # throttles
        self.owner = make_user("owner")
        self.line = make_line(self.owner)
        self.esim_line = make_line(self.owner, esim=True, msisdn="447700900222")
        self.api = APIClient()
        self.api.force_authenticate(self.owner)
        patcher = mock.patch(ALERT)
        patcher.start()
        self.addCleanup(patcher.stop)

    def report(self, line=None, **body):
        line = line or self.line
        return self.api.post(f"/api/v1/lines/{line.uuid}/security-incident/",
                             {"reason": "stolen", "confirm": True, **body}, format="json")


@SELF_REPORT_ON
class SecurityIncidentApiTests(ApiTestBase):
    def test_needs_sign_in(self):
        self.assertEqual(APIClient().post(f"/api/v1/lines/{self.line.uuid}/security-incident/",
                                          {"reason": "lost", "confirm": True}, format="json").status_code, 401)

    def test_needs_explicit_confirmation(self):
        response = self.report(confirm="yes")
        self.assertEqual((response.status_code, response.json()["code"]), (422, "CONFIRMATION_REQUIRED"))
        self.assertFalse(LineSecurityIncident.objects.exists())

    def test_report_is_pending_until_the_network_confirms(self):
        response = self.report()
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response["Cache-Control"], "no-store")
        body = response.json()["incident"]
        self.assertEqual(body["bar_status"], "PENDING")
        self.assertEqual(body["message"], presenter.INCIDENT_COPY["pending"])
        self.assertIsNone(body["bar_confirmed_at"])
        self.assertEqual(body["contact"]["phone"], "+44 207 164 6399")
        self.assertNotIn("risk_signals", body)
        self.assertNotIn("has been barred", body["message"])

        again = self.report(reason="lost")
        self.assertEqual(again.status_code, 200)
        self.assertEqual(again.json()["incident"]["reference"], body["reference"])

    def test_confirmed_bar_shows_the_network_time(self):
        self.report()
        incident = LineSecurityIncident.objects.get()
        ops = make_user("ops", staff=True)
        ops.user_permissions.add(Permission.objects.get(codename="execute_bar"))
        ops = type(ops).objects.get(pk=ops.pk)
        incidents.record_bar_execution(incident, executor=ops, ticket_reference="OPS-1", status_before_bar="active")
        incidents.confirm_bar(incident, read=read(status="Suspended", active=False, sim_id=self.line.sim_id))

        body = self.api.get(f"/api/v1/lines/{self.line.uuid}/security-incident/").json()["incident"]
        self.assertEqual(body["bar_status"], "BARRED")
        self.assertTrue(body["message"].startswith("Your mobile service has been barred. The network confirmed this at"))
        self.assertIsNotNone(body["bar_confirmed_at"])

    def test_someone_elses_line_is_404(self):
        other_line = make_line(make_user("other"), msisdn="447700900999")
        self.assertEqual(self.report(line=other_line).status_code, 404)

    def test_no_incident(self):
        response = self.api.get(f"/api/v1/lines/{self.line.uuid}/security-incident/")
        self.assertIsNone(response.json()["incident"])
        self.assertTrue(response.json()["help"]["self_report_available"])

    def test_withdrawn_report_is_not_shown_as_pending(self):
        self.report()
        agent = make_user("agent", staff=True)
        agent.user_permissions.add(Permission.objects.get(codename="report_security_incident"))
        agent = type(agent).objects.get(pk=agent.pk)
        incidents.withdraw(LineSecurityIncident.objects.get(), actor=agent, reason="Found it")
        self.assertIsNone(self.api.get(f"/api/v1/lines/{self.line.uuid}/security-incident/").json()["incident"])


class AssistedOnlyApiTests(ApiTestBase):
    """G1: urgent self-service is off by default."""

    def test_report_is_refused_with_the_contact_details(self):
        response = self.report()
        self.assertEqual((response.status_code, response.json()["code"]), (403, "ASSISTED_ONLY"))
        body = response.json()
        self.assertEqual(body["message"], presenter.INCIDENT_COPY["assisted_only"])
        self.assertFalse(body["help"]["self_report_available"])
        self.assertEqual(body["help"]["contact"]["phone"], "+44 207 164 6399")
        self.assertEqual(body["help"]["contact"]["tel"], "+442071646399")
        self.assertIsNone(body["help"]["contact"]["after_hours"])
        self.assertTrue(body["help"]["contact"]["after_hours_note"])
        self.assertEqual(body["help"]["not_recorded_message"], presenter.INCIDENT_COPY["not_recorded"])
        self.assertFalse(LineSecurityIncident.objects.exists())

    def test_get_tells_the_frontend_self_report_is_off(self):
        body = self.api.get(f"/api/v1/lines/{self.line.uuid}/security-incident/").json()
        self.assertIsNone(body["incident"])
        self.assertFalse(body["help"]["self_report_available"])
        self.assertIn("contact our team from another phone", body["help"]["assisted_message"])


class ReplacementOptionsApiTests(ApiTestBase):
    def options(self, line=None):
        with mock.patch(READ, return_value=read()) as reader:
            response = self.api.get(f"/api/v1/lines/{(line or self.line).uuid}/sim-replacement-options/")
        return response, reader

    def test_default_sends_customers_to_contact_us(self):
        response, reader = self.options()
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(reader.call_count, 1)  # one supplier read for every reason
        self.assertEqual([r["reason"] for r in body["reasons"]], ["damaged", "lost", "stolen", "other"])
        self.assertTrue(all(r["requires_assistance"] and not r["available"] for r in body["reasons"]))
        self.assertEqual(body["contact"]["phone"], "+44 207 164 6399")

    @ON
    def test_on_mode_offers_damaged_and_deleted_esim(self):
        body = self.options()[0].json()
        damaged = next(r for r in body["reasons"] if r["reason"] == "damaged")
        self.assertTrue(damaged["available"])
        esim = self.options(self.esim_line)[0].json()
        self.assertEqual([r["reason"] for r in esim["reasons"]], ["lost", "stolen", "deleted_esim", "other"])

    @ON
    def test_supplier_down_is_503(self):
        with mock.patch(READ, return_value=read(ok=False)):
            response = self.api.get(f"/api/v1/lines/{self.line.uuid}/sim-replacement-options/")
        self.assertEqual(response.status_code, 503)


class ReplacementCaseApiTests(ApiTestBase):
    @ON
    def test_quote_then_create_with_idempotency(self):
        url = f"/api/v1/lines/{self.esim_line.uuid}/sim-replacements/"
        with mock.patch(READ, return_value=read()):
            signed = self.api.post(url + "quote/", {"reason": "deleted_esim", "device": ESIM_DEVICE},
                                   format="json").json()
            self.assertEqual(signed["charge"]["status"], "NO_CHARGE")
            body = {"reason": "deleted_esim", "device": ESIM_DEVICE, "quote": signed,
                    "consent": {"accepted": True, "wording_version": settings.SIM_CHANGE_CONSENT_VERSION}}
            first = self.api.post(url, body, format="json", HTTP_IDEMPOTENCY_KEY="replace-key-0001")
            again = self.api.post(url, body, format="json", HTTP_IDEMPOTENCY_KEY="replace-key-0001")
        self.assertEqual(first.status_code, 202, first.json())
        self.assertEqual(first.json()["case_kind"], "REPLACEMENT")
        self.assertEqual(first.json()["replacement_reason"], "deleted_esim")
        self.assertEqual(first.json()["message"], presenter.REPLACEMENT_COPY["accepted"])
        self.assertEqual(again.json()["case_id"], first.json()["case_id"])

    def test_customer_create_refused_by_default(self):
        with mock.patch(READ, return_value=read()):
            response = self.api.post(f"/api/v1/lines/{self.line.uuid}/sim-replacements/",
                                     {"reason": "damaged"}, format="json", HTTP_IDEMPOTENCY_KEY="replace-key-0002")
        self.assertEqual((response.status_code, response.json()["code"]), (403, "ASSISTED_ONLY"))

    def test_endpoints_never_cross_kinds(self):
        replacement_case = open_case(owner=self.owner, line=self.line, to_type="psim", kind="REPLACEMENT",
                                     reason="damaged")
        type_change = open_case(owner=self.owner, line=self.esim_line, to_type="psim")
        self.assertEqual(self.api.get(f"/api/v1/sim-replacements/{replacement_case.uuid}/").status_code, 200)
        self.assertEqual(self.api.get(f"/api/v1/sim-type-changes/{replacement_case.uuid}/").status_code, 404)
        self.assertEqual(self.api.get(f"/api/v1/sim-replacements/{type_change.uuid}/").status_code, 404)
        listed = self.api.get("/api/v1/sim-replacements/").json()["cases"]
        self.assertEqual([c["case_id"] for c in listed], [str(replacement_case.uuid)])

    def test_receipt_needs_explicit_confirmation(self):
        case = open_case(owner=self.owner, line=self.line, to_type="psim", kind="REPLACEMENT", reason="damaged")
        response = self.api.post(f"/api/v1/sim-replacements/{case.uuid}/confirm-receipt/",
                                 {"iccid": "8944"}, format="json")
        self.assertEqual((response.status_code, response.json()["code"]), (422, "CONFIRMATION_REQUIRED"))

    def test_other_customers_case_is_404(self):
        other = make_user("other")
        case = open_case(owner=other, line=make_line(other, msisdn="447700900888"), to_type="psim",
                         kind="REPLACEMENT", reason="damaged")
        self.assertEqual(self.api.get(f"/api/v1/sim-replacements/{case.uuid}/").status_code, 404)
        self.assertEqual(self.api.post(f"/api/v1/sim-replacements/{case.uuid}/cancel/").status_code, 404)

    def test_customer_can_cancel_before_the_swap(self):
        case = open_case(owner=self.owner, line=self.line, to_type="psim", kind="REPLACEMENT", reason="damaged")
        response = self.api.post(f"/api/v1/sim-replacements/{case.uuid}/cancel/", {}, format="json")
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.json()["message"], presenter.REPLACEMENT_COPY["cancelled"])
