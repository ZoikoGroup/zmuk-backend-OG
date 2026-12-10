"""Staff reactivate / suspend on the live network (CT-004 G8 / F3)."""

from unittest import mock

from django.contrib.auth.models import Permission
from django.test import TestCase
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient

from apps.sim_change.models import LineSecurityIncident
from apps.sim_change.services import incidents
from apps.sims.models import Sim, SimNetworkAction
from apps.sims.transatel_views import TransatelAdminThrottle

from .helpers import TEST_KEYS, make_line, make_user

API_CALL = "apps.sims.transatel_views._api_call"
DETAILS = {"reason": "Customer paid overdue bill", "ticket_reference": "SUP-123"}


def give(user, *codenames):
    user.user_permissions.add(*Permission.objects.filter(codename__in=codenames))
    return user


@TEST_KEYS
class StaffNetworkActionTests(TestCase):
    def setUp(self):
        patcher = mock.patch.object(TransatelAdminThrottle, "allow_request", return_value=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch("core.notify.notify_team_of_security_incident")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.line = make_line(make_user("owner"))
        self.iccid = self.line.sim.iccid
        self.staff = make_user("ops", staff=True)

    def post(self, user, action, data=None):
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Token {Token.objects.get_or_create(user=user)[0].key}")
        return client.post(f"/api/v1/transatel/{action}/{self.iccid}/", data or DETAILS, format="json")

    def report(self):
        agent = give(make_user("agent", staff=True), "report_security_incident")
        with self.captureOnCommitCallbacks(execute=True):
            incidents.report(self.line, reported_by=agent, reason="stolen",
                             channel=LineSecurityIncident.Channel.ASSISTED)

    @mock.patch(API_CALL)
    def test_staff_without_the_permission_refused(self, api):
        self.assertEqual(self.post(self.staff, "reactivate").status_code, 403)
        self.assertEqual(self.post(self.staff, "suspend").status_code, 403)
        api.assert_not_called()

    @mock.patch(API_CALL)
    def test_non_staff_refused_even_with_the_permission(self, api):
        user = give(make_user("customer"), "reactivate_sim_on_network")
        self.assertEqual(self.post(user, "reactivate").status_code, 403)
        api.assert_not_called()

    @mock.patch(API_CALL)
    def test_reason_and_ticket_required(self, api):
        give(self.staff, "reactivate_sim_on_network")
        response = self.post(self.staff, "reactivate", {"reason": "short"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(set(response.json()["errors"]), {"reason", "ticket_reference"})
        api.assert_not_called()
        self.assertFalse(SimNetworkAction.objects.exists())

    @mock.patch(API_CALL, return_value=(True, {"ok": True}, 200))
    def test_reactivate_sent_and_recorded(self, api):
        give(self.staff, "reactivate_sim_on_network")
        self.assertEqual(self.post(self.staff, "reactivate").status_code, 200)
        api.assert_called_once()
        record = SimNetworkAction.objects.get()
        self.assertEqual((record.action, record.outcome, record.requested_by, record.ticket_reference,
                          record.sim_id, record.supplier_http_status),
                         ("reactivate", "sent", self.staff, "SUP-123", self.line.sim_id, 200))
        self.assertNotIn(self.iccid, record.iccid_masked)

    @mock.patch(API_CALL)
    def test_reactivate_refused_on_security_hold_with_no_override(self, api):
        give(self.staff, "reactivate_sim_on_network")
        self.report()
        response = self.post(self.staff, "reactivate")
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["code"], "SECURITY_HOLD")
        api.assert_not_called()
        record = SimNetworkAction.objects.get()
        self.assertEqual((record.outcome, record.blockers), ("refused", ["LINE_SECURITY_HOLD"]))

    @mock.patch(API_CALL)
    def test_superuser_also_refused_on_security_hold(self, api):
        boss = make_user("boss", staff=True)
        boss.is_superuser = True
        boss.save(update_fields=["is_superuser"])
        self.report()
        self.assertEqual(self.post(boss, "reactivate").status_code, 409)
        api.assert_not_called()

    @mock.patch(API_CALL)
    def test_retired_sim_refused(self, api):
        give(self.staff, "reactivate_sim_on_network")
        Sim.objects.filter(pk=self.line.sim_id).update(inventory=Sim.Inventory.RETIRED)
        self.assertEqual(self.post(self.staff, "reactivate").status_code, 409)
        api.assert_not_called()

    @mock.patch(API_CALL, return_value=(False, {"error": "no"}, 502))
    def test_supplier_failure_recorded(self, api):
        give(self.staff, "reactivate_sim_on_network")
        self.assertEqual(self.post(self.staff, "reactivate").status_code, 502)
        self.assertEqual(SimNetworkAction.objects.get().outcome, "failed")

    @mock.patch(API_CALL, return_value=(True, {}, 200))
    def test_suspend_allowed_during_a_hold_and_recorded_without_our_fields(self, api):
        give(self.staff, "suspend_sim_on_network")
        self.report()
        self.assertEqual(self.post(self.staff, "suspend").status_code, 200)
        self.assertEqual(api.call_args.kwargs["data"], {})
        self.assertEqual(SimNetworkAction.objects.get().action, "suspend")

    def test_records_are_append_only(self):
        record = SimNetworkAction.objects.create(action="suspend", reason="x" * 10, ticket_reference="T",
                                                 outcome="sent")
        with self.assertRaises(ValueError):
            record.save()
        with self.assertRaises(ValueError):
            record.delete()

    @mock.patch(API_CALL)
    def test_unknown_sim_refused_fail_closed(self, api):
        give(self.staff, "reactivate_sim_on_network")
        self.iccid = "8944999999999999999"
        response = self.post(self.staff, "reactivate")
        self.assertEqual((response.status_code, response.json()["code"]), (409, "SIM_NOT_RECOGNISED"))
        api.assert_not_called()
        self.assertEqual(SimNetworkAction.objects.get().outcome, "refused")

    @mock.patch(API_CALL, side_effect=TimeoutError("read timed out"))
    def test_supplier_exception_still_recorded(self, api):
        give(self.staff, "suspend_sim_on_network")
        response = self.post(self.staff, "suspend")
        self.assertEqual(response.status_code, 502)
        record = SimNetworkAction.objects.get()
        self.assertEqual((record.outcome, record.blockers), ("failed", ["ERROR: TimeoutError"]))


class SupportContactTests(TestCase):
    def test_blank_values_keep_the_default(self):
        from django.test import override_settings

        from core.contact import phone, support_contact

        with override_settings(SUPPORT_CONTACT={"phone": "", "hours": "  ", "after_hours": ""}):
            self.assertEqual(phone(), "+44 207 164 6399")
            self.assertTrue(support_contact()["hours"].startswith("Mon"))
