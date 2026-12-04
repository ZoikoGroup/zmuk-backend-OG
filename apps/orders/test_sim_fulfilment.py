"""Paid checkouts activate their SIMs on the server (incident 1 Dec 2026).

Transatel is always faked here: `apps.sims.fulfilment.get_service` is patched,
so no test can reach the live API. Stripe is faked too
(`payment_verification.retrieve_intent`), and the purchase supplier-write
switch is turned on in `Base` (it is off by default, U4/G4).
"""

from datetime import timedelta
from io import StringIO
from types import SimpleNamespace
from unittest import mock
from uuid import uuid4

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core import mail
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from apps.orders import sim_fulfilment
from apps.orders.models import CheckoutPayment
from apps.orders.views import _process_checkout_payment
from apps.sim_orders.models import SimCartOrder
from apps.sims import supplier_switch
from apps.sims.models import Order, Sim
from apps.sims.transatel.exceptions import TransatelAPIError

User = get_user_model()


class FakeTransatel:
    """Stands in for TransatelService. `fail` is raised by activate_order_sim."""

    def __init__(self, fail=None):
        self.fail = fail
        self.activations = []

    def activate_order_sim(self, serial_number, package_code, order_reference,
                           country_code=None, subscriber_info=None):
        self.activations.append((serial_number, package_code, order_reference))
        if self.fail:
            raise self.fail
        return {"transaction_id": f"TX-{len(self.activations)}", "msisdn": "",
                "contact": {"status": "success"}, "prior_status": "Available",
                "post_status": "Active", "already_active": False}

    def get_esim_qr(self, serial):
        return None  # profile not ready yet: the QR job sends it later


def plan_line(sim="esim", quantity=1, transatel_id="TSL_UK_DATA_10GB"):
    """A cart line as stored on the payment after server-side pricing."""
    return {
        "type": "plan", "plan_id": 24, "id": 24, "title": "Zoiko Standard 10GB",
        "cartKey": f"plan-24-30-{sim}", "quantity": quantity, "price": 14.99,
        "simType": "eSIM" if sim == "esim" else "pSIM", "simTypeKey": sim,
        "transatelID": transatel_id,
        "_raw": {"type": "plan", "metadata": {"simType": sim, "transatelID": transatel_id}},
    }


def product_line():
    return {"type": "product", "id": 7, "title": "Phone", "quantity": 1, "price": 199.0,
            "simType": "pSIM", "simTypeKey": "psim", "transatelID": "",
            "_raw": {"type": "product"}}


def add_stock(n=1, sim="esim", start=1):
    for i in range(start, start + n):
        Sim.objects.create(
            iccid=f"89440000000000{i:05d}", serial_number=f"SN{i}", msisdn=f"4470000{i:05d}",
            type_of_sim="eUICC" if sim == "esim" else "UICC", provisioning_status="available",
        )


def paid_payment(cart=None, **extra):
    fields = {
        "email": "buyer@example.com", "amount_pence": 1499, "currency": "gbp",
        "status": CheckoutPayment.STATUS_PAID, "stripe_payment_intent_id": f"pi_test_{uuid4().hex[:12]}",
        "payload": {
            "billingAddress": {"firstName": "Bo", "lastName": "Buyer", "email": "buyer@example.com",
                               "city": "", "street": "", "zip": "", "houseNumber": "", "companyName": ""},
            "shippingAddress": {}, "cart": cart if cart is not None else [plan_line()],
            "totals": {"total": "14.99"}, "coupon": None,
        },
    }
    return CheckoutPayment.objects.create(**{**fields, **extra})


def stripe_intent_for(intent_id):
    """What Stripe would say about a checkout's pinned payment: paid in full."""
    payment = CheckoutPayment.objects.get(stripe_payment_intent_id=intent_id)
    return {"id": intent_id, "status": "succeeded", "livemode": False,
            "amount": payment.amount_pence, "amount_received": payment.amount_pence,
            "currency": payment.currency, "metadata": {"order_ref": payment.order_ref},
            "latest_charge": {"id": "ch_1", "refunded": False, "amount_refunded": 0, "disputed": False}}


def sim_alerts():
    return [m for m in mail.outbox if m.subject.startswith("ACTION NEEDED")]


@override_settings(SIM_FULFILMENT_MODE="inline", STRIPE_SECRET_KEY="sk_test_dummy")
class Base(TestCase):

    def setUp(self):
        self.transatel = FakeTransatel()
        patcher = mock.patch("apps.sims.fulfilment.get_service", side_effect=lambda: self.transatel)
        patcher.start()
        self.addCleanup(patcher.stop)
        # Activation re-checks the payment with Stripe (U4/G1): fake a paid one.
        stripe_patch = mock.patch("apps.orders.payment_verification.retrieve_intent", side_effect=stripe_intent_for)
        stripe_patch.start()
        self.addCleanup(stripe_patch.stop)
        # Supplier writes are OFF by default (U4/G4); these tests run with them on.
        supplier_switch.set_switch("purchase", True, reason="Tests: purchase writes on")

    def process(self, payment):
        with self.captureOnCommitCallbacks(execute=True):
            _process_checkout_payment(payment)
        payment.refresh_from_db()
        return payment

    def age(self, payment, **delta):
        """Move the payment's timestamps into the past."""
        past = timezone.now() - timedelta(**delta)
        CheckoutPayment.objects.filter(pk=payment.pk).update(updated_at=past, sim_attempted_at=past)

    def reconcile(self):
        out = StringIO()
        call_command("reconcile_sim_orders", stdout=out, stderr=out)
        return out.getvalue()


class PaidOrderTests(Base):

    def test_paid_esim_order_is_activated_on_transatel(self):
        add_stock()
        payment = self.process(paid_payment())

        self.assertEqual(self.transatel.activations, [("SN1", "TSL_UK_DATA_10GB", payment.order_ref)])
        self.assertEqual(payment.sim_status, CheckoutPayment.SIM_DONE)
        self.assertEqual(payment.sim_attempts, 1)
        order = Order.objects.get(order_reference=payment.order_ref)
        self.assertEqual(order.status, Order.STATUS_COMPLETED)
        self.assertEqual(order.billing_email, "buyer@example.com")
        sim = Sim.objects.get(iccid="8944000000000000001")
        self.assertEqual(sim.inventory, Sim.Inventory.ACTIVATED)
        self.assertEqual(sim.order_reference, payment.order_ref)
        cart_order = SimCartOrder.objects.get()
        self.assertEqual(cart_order.status, SimCartOrder.STATUS_COMPLETED)
        self.assertEqual(cart_order.raw_data["checkout_order_ref"], payment.order_ref)
        self.assertEqual(sim_alerts(), [])

    def test_two_esims_in_one_order(self):
        add_stock(2)
        payment = self.process(paid_payment([plan_line(quantity=2)]))
        self.assertEqual(len(self.transatel.activations), 2)
        self.assertEqual(payment.sim_status, CheckoutPayment.SIM_DONE)

    def test_webhook_and_confirm_landing_together_make_one_order(self):
        add_stock(2)
        payment = paid_payment()
        first = CheckoutPayment.objects.get(pk=payment.pk)
        second = CheckoutPayment.objects.get(pk=payment.pk)  # loaded before the first finished
        with mock.patch("apps.orders.views._send_checkout_receipt") as receipt:
            self.process(first)
            self.process(second)

        self.assertEqual(SimCartOrder.objects.count(), 1)
        self.assertEqual(len(self.transatel.activations), 1)
        self.assertEqual(receipt.call_count, 1)
        self.assertTrue(second.processed)

    def test_running_fulfilment_again_does_nothing(self):
        add_stock(2)
        payment = self.process(paid_payment())
        self.assertEqual(sim_fulfilment.fulfil_payment(payment.pk), "skipped")
        self.assertIn("Nothing to do", self.reconcile())
        self.assertEqual(len(self.transatel.activations), 1)

    def test_products_only_order_needs_no_sim(self):
        payment = self.process(paid_payment([product_line()]))
        self.assertEqual(payment.sim_status, CheckoutPayment.SIM_NONE)
        self.assertEqual(self.transatel.activations, [])

    def test_unpaid_payment_is_never_activated(self):
        add_stock()
        payment = paid_payment(status=CheckoutPayment.STATUS_PENDING, sim_status=CheckoutPayment.SIM_PENDING)
        self.assertEqual(sim_fulfilment.fulfil_payment(payment.pk), "skipped")
        self.assertEqual(self.transatel.activations, [])

    def test_older_payments_are_never_activated_automatically(self):
        # Paid and processed before this fix: sim_status stays blank.
        add_stock()
        payment = paid_payment(processed=True)
        self.age(payment, hours=1)
        self.assertEqual(sim_fulfilment.fulfil_payment(payment.pk), "skipped")
        self.assertIn("Nothing to do", self.reconcile())
        self.assertEqual(self.transatel.activations, [])


class FailureTests(Base):

    def test_rejected_activation_fails_alerts_and_is_retried(self):
        add_stock()
        self.transatel.fail = TransatelAPIError("Package not allowed", status_code=400)
        payment = self.process(paid_payment())

        self.assertEqual(payment.sim_status, CheckoutPayment.SIM_FAILED)
        self.assertIn("Package not allowed", payment.sim_last_error)
        self.assertEqual(Sim.objects.get().inventory, Sim.Inventory.IN_STOCK)  # back in stock
        self.assertEqual(len(sim_alerts()), 1)
        self.assertIn(payment.order_ref, sim_alerts()[0].subject)

        # Too soon to retry.
        self.reconcile()
        self.assertEqual(len(self.transatel.activations), 1)

        # Later, Transatel accepts it.
        self.transatel.fail = None
        self.age(payment, minutes=10)
        self.reconcile()
        payment.refresh_from_db()
        self.assertEqual(payment.sim_status, CheckoutPayment.SIM_DONE)
        self.assertEqual(payment.sim_attempts, 2)

    def test_retries_stop_after_max_attempts(self):
        add_stock()
        self.transatel.fail = TransatelAPIError("Rejected", status_code=400)
        payment = self.process(paid_payment())
        for _ in range(5):
            self.age(payment, minutes=10)
            self.reconcile()
        payment.refresh_from_db()
        self.assertEqual(payment.sim_status, CheckoutPayment.SIM_FAILED)
        self.assertEqual(payment.sim_attempts, sim_fulfilment.MAX_ATTEMPTS)
        self.assertEqual(len(self.transatel.activations), sim_fulfilment.MAX_ATTEMPTS)
        self.assertIn("after 3 attempts", sim_alerts()[-1].subject)

    def test_team_can_retry_by_setting_pending(self):
        add_stock()
        self.transatel.fail = TransatelAPIError("Rejected", status_code=400)
        payment = paid_payment(processed=True, sim_status=CheckoutPayment.SIM_FAILED,
                               sim_attempts=sim_fulfilment.MAX_ATTEMPTS)
        self.transatel.fail = None
        CheckoutPayment.objects.filter(pk=payment.pk).update(sim_status=CheckoutPayment.SIM_PENDING)
        self.age(payment, minutes=10)
        self.reconcile()
        payment.refresh_from_db()
        self.assertEqual(payment.sim_status, CheckoutPayment.SIM_DONE)

    def test_no_answer_from_transatel_needs_review_and_is_never_retried(self):
        add_stock()
        self.transatel.fail = TransatelAPIError("Request failed: timed out", status_code=None)
        payment = self.process(paid_payment())

        self.assertEqual(payment.sim_status, CheckoutPayment.SIM_REVIEW)
        self.assertIn("may have been activated", payment.sim_last_error)
        self.age(payment, hours=1)
        self.reconcile()
        self.assertEqual(len(self.transatel.activations), 1)
        self.assertEqual(len(sim_alerts()), 1)

    def test_transatel_server_error_needs_review(self):
        add_stock()
        self.transatel.fail = TransatelAPIError("Bad gateway", status_code=502)
        payment = self.process(paid_payment())
        self.assertEqual(payment.sim_status, CheckoutPayment.SIM_REVIEW)

    def test_no_stock_fails_then_succeeds_when_stock_arrives(self):
        payment = self.process(paid_payment())
        self.assertEqual(payment.sim_status, CheckoutPayment.SIM_FAILED)
        self.assertIn("Insufficient esim inventory", payment.sim_last_error)
        self.assertEqual(self.transatel.activations, [])

        add_stock()
        self.age(payment, minutes=10)
        self.reconcile()
        payment.refresh_from_db()
        self.assertEqual(payment.sim_status, CheckoutPayment.SIM_DONE)

    def test_only_some_sims_activated_needs_review(self):
        add_stock(1)  # two ordered, one in stock
        payment = self.process(paid_payment([plan_line(quantity=1), plan_line(quantity=1, transatel_id="TSL_OTHER")]))
        self.assertEqual(payment.sim_status, CheckoutPayment.SIM_REVIEW)
        self.assertIn("Only 1 of 2", payment.sim_last_error)

    def test_plan_without_transatel_code_needs_review(self):
        add_stock()
        payment = self.process(paid_payment([plan_line(transatel_id="")]))
        self.assertEqual(payment.sim_status, CheckoutPayment.SIM_REVIEW)
        self.assertIn("no Transatel plan code", payment.sim_last_error)
        self.assertEqual(self.transatel.activations, [])
        self.assertEqual(len(sim_alerts()), 1)

    def test_transatel_not_configured_fails_without_touching_stock(self):
        add_stock()
        from apps.sims.transatel.exceptions import TransatelNotConfigured
        with mock.patch("apps.sims.fulfilment.get_service", side_effect=TransatelNotConfigured("not configured")):
            payment = self.process(paid_payment())
        self.assertEqual(payment.sim_status, CheckoutPayment.SIM_FAILED)
        self.assertEqual(Sim.objects.get().inventory, Sim.Inventory.IN_STOCK)

    def test_unexpected_error_needs_review(self):
        add_stock()
        with mock.patch("apps.sims.fulfilment.reservations.assign_to_order", side_effect=RuntimeError("db gone")):
            payment = self.process(paid_payment())
        self.assertEqual(payment.sim_status, CheckoutPayment.SIM_REVIEW)
        self.assertIn("db gone", payment.sim_last_error)

    def test_order_with_an_activated_sim_is_never_activated_again(self):
        add_stock(2)
        payment = paid_payment(processed=True, sim_status=CheckoutPayment.SIM_FAILED, sim_attempts=1)
        Sim.objects.filter(iccid="8944000000000000001").update(
            inventory=Sim.Inventory.ACTIVATED, order_reference=payment.order_ref)
        self.age(payment, minutes=10)
        self.reconcile()
        payment.refresh_from_db()
        self.assertEqual(payment.sim_status, CheckoutPayment.SIM_REVIEW)
        self.assertEqual(self.transatel.activations, [])
        self.assertEqual(len(sim_alerts()), 1)


class ReconcileTests(Base):

    @override_settings(SIM_FULFILMENT_MODE="off")
    def test_pending_order_missed_at_payment_is_picked_up(self):
        add_stock()
        payment = self.process(paid_payment())
        self.assertEqual(payment.sim_status, CheckoutPayment.SIM_PENDING)

        self.reconcile()  # within the grace period: leave it for the inline run
        self.assertEqual(self.transatel.activations, [])

        self.age(payment, minutes=5)
        self.assertIn("done", self.reconcile())
        payment.refresh_from_db()
        self.assertEqual(payment.sim_status, CheckoutPayment.SIM_DONE)

    def test_run_that_never_finished_is_flagged_for_review(self):
        add_stock()
        payment = paid_payment(processed=True, sim_status=CheckoutPayment.SIM_PROCESSING, sim_attempts=1)
        self.age(payment, minutes=20)
        self.reconcile()
        payment.refresh_from_db()
        self.assertEqual(payment.sim_status, CheckoutPayment.SIM_REVIEW)
        self.assertEqual(self.transatel.activations, [])
        self.assertEqual(len(sim_alerts()), 1)

    def test_dry_run_changes_nothing(self):
        add_stock()
        payment = paid_payment(processed=True, sim_status=CheckoutPayment.SIM_PENDING)
        self.age(payment, minutes=5)
        out = StringIO()
        call_command("reconcile_sim_orders", "--dry-run", stdout=out)
        self.assertIn("would activate", out.getvalue())
        payment.refresh_from_db()
        self.assertEqual(payment.sim_status, CheckoutPayment.SIM_PENDING)
        self.assertEqual(self.transatel.activations, [])


class DispatchTests(TestCase):

    def test_tests_never_activate_by_default(self):
        self.assertEqual(settings.SIM_FULFILMENT_MODE, "off")

    @override_settings(SIM_FULFILMENT_MODE="thread")
    def test_thread_mode_starts_after_commit(self):
        with mock.patch("apps.orders.sim_fulfilment.threading.Thread") as thread:
            with self.captureOnCommitCallbacks(execute=False) as callbacks:
                sim_fulfilment.dispatch(123)
            thread.assert_not_called()  # nothing before the order is saved
            for callback in callbacks:
                callback()
        thread.assert_called_once()
        thread.return_value.start.assert_called_once()


@override_settings(STRIPE_SECRET_KEY="sk_test_dummy", STRIPE_CHECKOUT_WEBHOOK_SECRET="whsec_test")
class EndToEndTests(Base):

    def test_stripe_webhook_activates_the_sim(self):
        add_stock()
        payment = paid_payment(status=CheckoutPayment.STATUS_PENDING)
        event = {"id": "evt_1", "type": "payment_intent.succeeded",
                 "data": {"object": {"id": payment.stripe_payment_intent_id,
                                     "metadata": {"order_ref": payment.order_ref}}}}
        with mock.patch("apps.orders.views.stripe.Webhook.construct_event", return_value=event), \
                self.captureOnCommitCallbacks(execute=True):
            res = self.client.post("/api/v1/checkout/webhook/", data=b"{}", content_type="application/json",
                                   HTTP_STRIPE_SIGNATURE="t=1,v1=x")
        self.assertEqual(res.status_code, 200)
        payment.refresh_from_db()
        self.assertEqual(payment.sim_status, CheckoutPayment.SIM_DONE)
        self.assertEqual(len(self.transatel.activations), 1)

    def test_page_confirm_only_reports_status(self):
        # U4/G1: the browser can no longer mark an order paid or start activation.
        add_stock()
        payment = paid_payment(status=CheckoutPayment.STATUS_PENDING)
        client = APIClient()
        with self.captureOnCommitCallbacks(execute=True):
            res = client.post("/api/v1/checkout/confirm/",
                              {"order_ref": payment.order_ref, "payment_intent_id": payment.stripe_payment_intent_id},
                              format="json")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["status"], "pending")
        self.assertFalse(res.json()["processed"])
        self.assertEqual(self.transatel.activations, [])
        payment.refresh_from_db()
        self.assertEqual(payment.status, CheckoutPayment.STATUS_PENDING)

        status = client.get(f"/api/v1/checkout/order-status/{payment.order_ref}/").json()
        self.assertEqual(status["status"], "pending")


class SimOrderEndpointTests(Base):
    URL = "/api/v1/sims/sim-orders/"
    BODY = {"order_reference": "MANUAL-1", "email": "buyer@example.com", "country_code": "UK",
            "items": [{"simType": "esim", "transatelID": "TSL_UK_DATA_10GB", "quantity": 1}]}

    def test_public_cannot_activate_sims(self):
        add_stock()
        client = APIClient()
        self.assertIn(client.post(self.URL, self.BODY, format="json").status_code, (401, 403))
        client.force_authenticate(User.objects.create_user("cust", "c@example.com", "pw"))
        self.assertEqual(client.post(self.URL, self.BODY, format="json").status_code, 403)
        self.assertEqual(self.transatel.activations, [])

    def test_staff_can_still_place_an_order_by_hand(self):
        add_stock()
        client = APIClient()
        client.force_authenticate(User.objects.create_user("staff", "s@example.com", "pw", is_staff=True))
        res = client.post(self.URL, self.BODY, format="json")
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertTrue(data["success"])
        self.assertEqual(data["order_reference"], "MANUAL-1")
        self.assertEqual(data["assigned"][0]["transaction_id"], "TX-1")

    def test_endpoint_responses_unchanged_on_failure(self):
        client = APIClient()
        client.force_authenticate(User.objects.create_user("staff", "s@example.com", "pw", is_staff=True))
        res = client.post(self.URL, self.BODY, format="json")  # no stock
        self.assertEqual(res.status_code, 409)
        self.assertFalse(res.json()["success"])
        self.assertIn("Insufficient esim inventory", res.json()["message"])
