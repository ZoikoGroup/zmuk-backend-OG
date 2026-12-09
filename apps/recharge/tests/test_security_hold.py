"""Recharge never switches a lost / stolen or replaced SIM back on (CT-004 G8 / F2)."""

from types import SimpleNamespace
from unittest import mock

from django.contrib.auth.models import Permission
from django.test import TestCase
from rest_framework.test import APIClient

from apps.recharge import reactivation
from apps.recharge.models import ReactivationAttempt, RechargeModule, RechargeOrder
from apps.recharge.views import PaymentThrottle, TransatelLookupThrottle
from apps.sim_change.models import LineSecurityIncident
from apps.sim_change.services import incidents
from apps.sim_change.tests.helpers import TEST_KEYS, make_line, make_user
from apps.sims.models import Sim

NUMBER = "447700900123"
PHONE = "+447700900123"
HELD_ALERT = "core.notify.notify_ops_of_held_recharge"
REACTIVATE_API = "apps.recharge.reactivation.reactivate_sim_api"


@TEST_KEYS
class SecurityHoldBase(TestCase):
    def setUp(self):
        for throttle in (PaymentThrottle, TransatelLookupThrottle):
            patcher = mock.patch.object(throttle, "allow_request", return_value=True)
            patcher.start()
            self.addCleanup(patcher.stop)
        for target, attr in (("core.notify.notify_team_of_security_incident", "incident_alert"),
                             (HELD_ALERT, "held_alert")):
            patcher = mock.patch(target)
            setattr(self, attr, patcher.start())
            self.addCleanup(patcher.stop)
        RechargeModule.objects.create(key="recharge", name="Recharge", category="recharge",
                                      shortcode="recharge", enabled=True)
        self.owner = make_user("owner")
        self.line = make_line(self.owner, msisdn=NUMBER)
        self.sim = self.line.sim
        Sim.objects.filter(pk=self.sim.pk).update(serial_number=self.sim.iccid, msisdn=PHONE,
                                                  provisioning_status="Suspended")
        self.agent = make_user("agent", staff=True)
        self.agent.user_permissions.add(Permission.objects.get(codename="report_security_incident"))
        self.api = APIClient()

    def report(self):
        with self.captureOnCommitCallbacks(execute=True):
            incident, _ = incidents.report(self.line, reported_by=self.agent, reason="stolen",
                                           channel=LineSecurityIncident.Channel.ASSISTED)
        return incident

    def paid_order(self, **kw):
        values = dict(msisdn=PHONE, sim_serial=self.sim.iccid, amount_pence=1000,
                      status=RechargeOrder.STATUS_PROCESSING)
        values.update(kw)
        return RechargeOrder.objects.create(**values)


class GuardTests(SecurityHoldBase):
    def test_no_incident_allows(self):
        self.assertEqual(incidents.reactivation_blockers(sim_serial=self.sim.iccid, msisdn=PHONE), [])

    def test_open_incident_blocks_by_serial_and_by_number_in_any_format(self):
        self.report()
        self.assertEqual(incidents.reactivation_blockers(sim_serial=self.sim.iccid), ["LINE_SECURITY_HOLD"])
        for number in (PHONE, NUMBER, "07700900123", "7700900123"):
            self.assertEqual(incidents.reactivation_blockers(msisdn=number), ["LINE_SECURITY_HOLD"], number)

    def test_closed_incident_does_not_block(self):
        incident = self.report()
        LineSecurityIncident.objects.filter(pk=incident.pk).update(status=LineSecurityIncident.Status.CLOSED)
        self.assertEqual(incidents.reactivation_blockers(sim_serial=self.sim.iccid, msisdn=PHONE), [])

    def test_retired_sim_blocks_even_without_an_incident(self):
        Sim.objects.filter(pk=self.sim.pk).update(inventory=Sim.Inventory.RETIRED, msisdn="")
        self.assertEqual(incidents.reactivation_blockers(sim_serial=self.sim.iccid), ["SIM_RETIRED"])

    def test_reported_sim_still_blocked_after_line_moved_to_a_new_sim(self):
        self.report()
        new_sim = Sim.objects.create(iccid="8944000000000055555", type_of_sim="UICC")
        type(self.line).objects.filter(pk=self.line.pk).update(sim=new_sim, current_msisdn="447700900999")
        self.assertIn("LINE_SECURITY_HOLD", incidents.reactivation_blockers(sim_serial=self.sim.iccid))

    def test_unknown_legacy_sim_is_allowed(self):
        self.report()
        self.assertEqual(incidents.reactivation_blockers(sim_serial="8944999999999999999",
                                                         msisdn="+447700111222"), [])


class BeforePaymentTests(SecurityHoldBase):
    def create_payload(self):
        return {"msisdn": PHONE, "module": "recharge", "amount": "10.00", "sim_serial": self.sim.iccid,
                "sim_iccid": self.sim.iccid}

    @mock.patch("apps.recharge.services.create_payment_intent")
    def test_create_intent_refused_before_stripe(self, create_intent):
        self.report()
        response = self.api.post("/api/recharge/create-intent/", self.create_payload(), format="json")
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["code"], "SECURITY_HOLD")
        self.assertIn("+44 207 164 6399", response.json()["message"])
        create_intent.assert_not_called()
        self.assertFalse(RechargeOrder.objects.exists())

    @mock.patch("apps.recharge.services.create_checkout_session")
    def test_create_checkout_refused_before_stripe(self, create_session):
        self.report()
        response = self.api.post("/api/recharge/create/", self.create_payload(), format="json")
        self.assertEqual(response.status_code, 409)
        create_session.assert_not_called()

    @mock.patch("apps.recharge.services.create_checkout_session")
    def test_number_only_order_refused_too(self, create_session):
        self.report()
        payload = {"msisdn": "07700900123", "module": "recharge", "amount": "10.00"}
        self.assertEqual(self.api.post("/api/recharge/create/", payload, format="json").status_code, 409)

    @mock.patch("apps.recharge.services.create_payment_intent")
    def test_normal_customer_unaffected(self, create_intent):
        create_intent.return_value = SimpleNamespace(id="pi_1", client_secret="pi_1_secret")
        response = self.api.post("/api/recharge/create-intent/", self.create_payload(), format="json")
        self.assertEqual(response.status_code, 201)

    def _validate(self):
        client = mock.MagicMock()
        client.get.return_value = {"success": True, "status_code": 200,
                                   "data": {"simSerial": self.sim.iccid, "status": "Suspended"}}
        with mock.patch("apps.recharge.views.TransatelClient", return_value=client):
            return self.api.post("/api/recharge/validate-phone/", {"phone_number": PHONE}, format="json")

    def test_number_check_offers_no_recharge_and_hides_the_reason(self):
        self.report()
        body = self._validate().json()
        self.assertEqual(body["code"], "SECURITY_HOLD")
        self.assertFalse(body["sim"]["rechargeable"])
        self.assertFalse(body["sim"]["needs_reactivation"])
        self.assertNotIn("stolen", body["message"].lower())
        self.assertIn("+44 207 164 6399", body["message"])

    def test_number_check_unchanged_for_a_normal_suspended_line(self):
        body = self._validate().json()
        self.assertIsNone(body["code"])
        self.assertTrue(body["sim"]["rechargeable"])
        self.assertTrue(body["sim"]["needs_reactivation"])


class AtReactivationTests(SecurityHoldBase):
    @mock.patch(REACTIVATE_API)
    def test_paid_order_held_nothing_sent_ops_alerted_once(self, api):
        order = self.paid_order()
        self.report()
        attempt = reactivation.reactivate_for_order(order)
        api.assert_not_called()
        order.refresh_from_db()
        self.assertEqual(attempt.status, ReactivationAttempt.STATUS_SECURITY_HOLD)
        self.assertEqual(order.status, RechargeOrder.STATUS_ON_HOLD_SECURITY)
        self.held_alert.assert_called_once_with(order.order_ref, ["LINE_SECURITY_HOLD"])
        reactivation.reactivate_for_order(order)  # webhook arrives later
        self.held_alert.assert_called_once()
        api.assert_not_called()

    @mock.patch(REACTIVATE_API)
    def test_held_stays_held_after_incident_closes_until_ops_release(self, api):
        order = self.paid_order()
        incident = self.report()
        reactivation.reactivate_for_order(order)
        LineSecurityIncident.objects.filter(pk=incident.pk).update(status=LineSecurityIncident.Status.CLOSED)
        reactivation.reactivate_for_order(order)
        api.assert_not_called()
        self.assertEqual(reactivation.retry_failed_reactivations()["held"], 0)  # never picked up
        api.assert_not_called()

        api.return_value = {"transactionId": "tx-1"}
        attempt = reactivation.release_security_hold(order)
        api.assert_called_once()
        order.refresh_from_db()
        self.assertEqual((attempt.status, order.status),
                         (ReactivationAttempt.STATUS_SUCCESS, RechargeOrder.STATUS_COMPLETED))

    @mock.patch(REACTIVATE_API)
    def test_release_refused_while_still_on_hold(self, api):
        order = self.paid_order()
        self.report()
        reactivation.reactivate_for_order(order)
        with self.assertRaises(reactivation.ReleaseRefused):
            reactivation.release_security_hold(order)
        api.assert_not_called()

    @mock.patch(REACTIVATE_API)
    def test_retry_job_holds_a_pending_attempt_whose_sim_went_on_hold(self, api):
        order = self.paid_order()
        ReactivationAttempt.objects.create(order=order, sim_serial=order.sim_serial,
                                           idempotency_key="k-retry", status=ReactivationAttempt.STATUS_FAILED,
                                           attempts=1)
        self.report()
        self.assertEqual(reactivation.retry_failed_reactivations(),
                         {"succeeded": 0, "failed": 0, "skipped": 0, "held": 1})
        api.assert_not_called()

    @mock.patch(REACTIVATE_API)
    def test_retired_sim_never_reactivated(self, api):
        order = self.paid_order()
        Sim.objects.filter(pk=self.sim.pk).update(inventory=Sim.Inventory.RETIRED)
        attempt = reactivation.reactivate_for_order(order)
        self.assertEqual(attempt.status, ReactivationAttempt.STATUS_SECURITY_HOLD)
        api.assert_not_called()

    @mock.patch(REACTIVATE_API, return_value={"transactionId": "tx-9"})
    def test_normal_suspended_customer_reactivated_as_before(self, api):
        order = self.paid_order()
        attempt = reactivation.reactivate_for_order(order)
        api.assert_called_once()
        self.assertEqual(attempt.status, ReactivationAttempt.STATUS_SUCCESS)

    @mock.patch(REACTIVATE_API)
    @mock.patch("apps.recharge.services.retrieve_payment_intent")
    def test_confirm_tells_the_customer_to_call_us(self, retrieve, api):
        order = self.paid_order(status=RechargeOrder.STATUS_PENDING, stripe_payment_intent_id="pi_9")
        retrieve.return_value = SimpleNamespace(status="succeeded", amount=1000)
        self.report()
        with mock.patch("apps.recharge.views._notify_team_of_recharge"):
            response = self.api.post("/api/recharge/confirm/",
                                     {"order_ref": order.order_ref, "payment_intent_id": "pi_9"}, format="json")
        body = response.json()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(body["code"], "SECURITY_HOLD")
        self.assertFalse(body["reactivation_pending"])
        self.assertIn("+44 207 164 6399", body["message"])
        api.assert_not_called()
        # A second confirm (or the webhook) changes nothing.
        response = self.api.post("/api/recharge/confirm/",
                                 {"order_ref": order.order_ref, "payment_intent_id": "pi_9"}, format="json")
        self.assertEqual(response.json()["code"], "SECURITY_HOLD")
        api.assert_not_called()


class ReviewFixTests(SecurityHoldBase):
    def test_international_0044_format_is_held(self):
        self.report()
        self.assertEqual(incidents.reactivation_blockers(msisdn="0044 7700 900123"), ["LINE_SECURITY_HOLD"])

    @mock.patch(REACTIVATE_API, return_value={"transactionId": "tx-r"})
    def test_release_runs_even_after_retries_were_used_up(self, api):
        order = self.paid_order(status=RechargeOrder.STATUS_ON_HOLD_SECURITY)
        ReactivationAttempt.objects.create(order=order, sim_serial=order.sim_serial, idempotency_key="k-max",
                                           status=ReactivationAttempt.STATUS_SECURITY_HOLD,
                                           attempts=reactivation.MAX_ATTEMPTS)
        attempt = reactivation.release_security_hold(order)
        api.assert_called_once()
        self.assertEqual(attempt.status, ReactivationAttempt.STATUS_SUCCESS)

    @mock.patch(REACTIVATE_API)
    @mock.patch("apps.recharge.views._send_recharge_receipt")
    def test_held_order_gets_no_receipt_on_session_confirm(self, receipt, api):
        order = self.paid_order(status=RechargeOrder.STATUS_PENDING, stripe_session_id="cs_1")
        self.report()
        session = SimpleNamespace(payment_status="paid", payment_intent="pi_s")
        with mock.patch("apps.recharge.services._init"), \
                mock.patch("stripe.checkout.Session.retrieve", return_value=session), \
                mock.patch("apps.recharge.views._notify_team_of_recharge"):
            response = self.api.post("/api/recharge/confirm-session/", {"order_ref": order.order_ref}, format="json")
        self.assertEqual(response.json()["code"], "SECURITY_HOLD")
        receipt.assert_not_called()
        api.assert_not_called()

    @mock.patch(REACTIVATE_API, return_value={"transactionId": "tx-w"})
    @mock.patch("apps.recharge.views._send_recharge_receipt")
    def test_webhook_receipt_after_outcome(self, receipt, api):
        from apps.recharge import views

        held = self.paid_order(status=RechargeOrder.STATUS_PENDING)
        event = lambda ref: {"type": "checkout.session.completed",  # noqa: E731
                             "data": {"object": {"metadata": {"order_ref": ref}, "payment_intent": "pi_w"}}}
        self.report()
        with mock.patch("apps.recharge.services.construct_webhook_event", return_value=event(held.order_ref)), \
                mock.patch("apps.recharge.views._notify_team_of_recharge"):
            self.api.post("/api/recharge/webhook/", data=b"{}", content_type="application/json")
        receipt.assert_not_called()

        LineSecurityIncident.objects.update(status=LineSecurityIncident.Status.CLOSED)
        normal = self.paid_order(status=RechargeOrder.STATUS_PENDING)
        with mock.patch("apps.recharge.services.construct_webhook_event", return_value=event(normal.order_ref)), \
                mock.patch("apps.recharge.views._notify_team_of_recharge"):
            self.api.post("/api/recharge/webhook/", data=b"{}", content_type="application/json")
        receipt.assert_called_once()
        self.assertTrue(views)
