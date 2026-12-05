"""U4/G1 payment-to-order binding and the U4/G4 supplier-write switch.

CTO directive v1.3 (2 Dec 2026) acceptance tests:
  SEC-01  forged, swapped, reused, partly paid, wrong-currency, wrong-amount
          or test-mode payments never mark an order paid or create supplier work;
  SEC-02  browser confirm alone cannot authorise fulfilment; unsigned or replayed
          webhooks do not bypass validation; webhook + safety job together give
          one order and one supplier instruction;
  SEC-04  the supplier-write gate is enforced centrally and fails closed.

Stripe (`payment_verification.retrieve_intent`) and Transatel are faked.
"""

from io import StringIO
from types import SimpleNamespace
from unittest import mock

import stripe
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.management import call_command
from django.db import IntegrityError, transaction
from django.test import TestCase, override_settings
from django.urls import reverse
from rest_framework.test import APIClient

from apps.orders import payment_verification as pv
from apps.orders import sim_fulfilment
from apps.orders.models import CheckoutPayment, StripeWebhookEvent
from apps.orders.test_sim_fulfilment import FakeTransatel, add_stock, plan_line
from apps.sim_orders.models import SimCartOrder
from apps.sims import supplier_switch
from apps.sims.models import Order, Sim, SupplierWriteSwitch, SupplierWriteSwitchChange
from apps.sims.transatel import SupplierWritesBlocked, TransatelService

User = get_user_model()
WEBHOOK = "/api/v1/checkout/webhook/"
CONFIRM = "/api/v1/checkout/confirm/"


def payment_with_intent(n=1, amount=1499, status=CheckoutPayment.STATUS_PENDING, **extra):
    fields = {
        "email": "buyer@example.com", "amount_pence": amount, "currency": "gbp", "status": status,
        "stripe_payment_intent_id": f"pi_{n}",
        "payload": {"billingAddress": {"firstName": "Bo", "lastName": "Buyer", "email": "buyer@example.com"},
                    "shippingAddress": {}, "cart": [plan_line()], "totals": {}, "coupon": None},
    }
    return CheckoutPayment.objects.create(**{**fields, **extra})


def good_intent(payment, **changes):
    intent = {
        "id": payment.stripe_payment_intent_id, "status": "succeeded", "livemode": False,
        "amount": payment.amount_pence, "amount_received": payment.amount_pence, "currency": "gbp",
        "metadata": {"order_ref": payment.order_ref},
        "latest_charge": {"id": "ch_1", "refunded": False, "amount_refunded": 0, "disputed": False},
    }
    intent.update(changes)
    return intent


@override_settings(SIM_FULFILMENT_MODE="inline", STRIPE_SECRET_KEY="sk_test_dummy",
                   STRIPE_CHECKOUT_WEBHOOK_SECRET="whsec_test")
class G1Base(TestCase):

    def setUp(self):
        self.transatel = FakeTransatel()
        patcher = mock.patch("apps.sims.fulfilment.get_service", side_effect=lambda: self.transatel)
        patcher.start()
        self.addCleanup(patcher.stop)

        self.stripe = {}  # intent id -> what Stripe says about it
        self.stripe_down = False

        def retrieve(intent_id):
            if self.stripe_down:
                raise pv.StripeUnavailable("APIConnectionError")
            return dict(self.stripe[intent_id])

        stripe_patch = mock.patch("apps.orders.payment_verification.retrieve_intent", side_effect=retrieve)
        self.retrieve = stripe_patch.start()
        self.addCleanup(stripe_patch.stop)
        supplier_switch.set_switch("purchase", True, reason="Tests: purchase writes on")

    def stripe_says(self, payment, **changes):
        self.stripe[payment.stripe_payment_intent_id] = good_intent(payment, **changes)

    def webhook(self, intent_id, order_ref, event_id="evt_1", etype="payment_intent.succeeded"):
        event = {"id": event_id, "type": etype,
                 "data": {"object": {"id": intent_id, "metadata": {"order_ref": order_ref}}}}
        with mock.patch("apps.orders.views.stripe.Webhook.construct_event", return_value=event), \
                self.captureOnCommitCallbacks(execute=True):
            return self.client.post(WEBHOOK, data=b"{}", content_type="application/json",
                                    HTTP_STRIPE_SIGNATURE="t=1,v1=x")

    def safety_job(self):
        out = StringIO()
        with self.captureOnCommitCallbacks(execute=True):
            call_command("verify_pending_payments", stdout=out, stderr=out)
        return out.getvalue()

    def age(self, payment, minutes=5):
        from datetime import timedelta

        from django.utils import timezone
        CheckoutPayment.objects.filter(pk=payment.pk).update(created_at=timezone.now() - timedelta(minutes=minutes))


# ── SEC-01: a payment must belong to the order, in full ─────────────────

class PaymentBindingTests(G1Base):

    def test_genuine_payment_via_webhook_is_paid_and_activated(self):
        add_stock()
        payment = payment_with_intent()
        self.stripe_says(payment)
        self.assertEqual(self.webhook("pi_1", payment.order_ref).status_code, 200)
        payment.refresh_from_db()
        self.assertEqual(payment.status, CheckoutPayment.STATUS_PAID)
        self.assertIsNotNone(payment.payment_verified_at)
        self.assertEqual(payment.sim_status, CheckoutPayment.SIM_DONE)
        self.assertEqual(len(self.transatel.activations), 1)

    def test_cheap_payment_cannot_confirm_an_expensive_order(self):
        """The G1 attack: pay a cheap order, present its payment for an expensive one."""
        add_stock(3)
        cheap = payment_with_intent(1, amount=500)
        expensive = payment_with_intent(2, amount=7500)
        self.stripe_says(cheap)
        self.webhook("pi_1", cheap.order_ref, event_id="evt_cheap")  # cheap order legitimately paid

        # Browser route: confirm/ is read-only now.
        res = APIClient().post(CONFIRM, {"order_ref": expensive.order_ref, "payment_intent_id": "pi_1"},
                               format="json")
        self.assertEqual(res.status_code, 200)
        self.assertFalse(res.json()["processed"])
        # Webhook route: a payment that isn't the order's pinned one is ignored.
        self.webhook("pi_1", expensive.order_ref, event_id="evt_forged")

        expensive.refresh_from_db()
        self.assertEqual(expensive.status, CheckoutPayment.STATUS_PENDING)
        self.assertEqual(expensive.stripe_payment_intent_id, "pi_2")  # pinned payment unchanged
        self.assertEqual(len(self.transatel.activations), 1)  # only the cheap order
        self.assertFalse(Order.objects.filter(order_reference=expensive.order_ref).exists())

    def test_confirm_never_marks_paid_even_with_the_right_payment(self):
        add_stock()
        payment = payment_with_intent()
        self.stripe_says(payment)
        res = APIClient().post(CONFIRM, {"order_ref": payment.order_ref, "payment_intent_id": "pi_1"},
                               format="json")
        self.assertEqual(res.json(), {"success": True, "order_ref": payment.order_ref,
                                      "processed": False, "status": "pending"})
        payment.refresh_from_db()
        self.assertEqual(payment.status, CheckoutPayment.STATUS_PENDING)
        self.retrieve.assert_not_called()
        self.assertEqual(self.transatel.activations, [])

    def test_refused_payments_never_mark_paid_or_reach_transatel(self):
        add_stock()
        cases = {
            "partly captured": ({"amount_received": 1000}, pv.AMOUNT_MISMATCH),
            "wrong amount": ({"amount": 999, "amount_received": 999}, pv.AMOUNT_MISMATCH),
            "wrong currency": ({"currency": "usd"}, pv.CURRENCY_MISMATCH),
            "live payment, test key": ({"livemode": True}, pv.MODE_MISMATCH),
            "not succeeded": ({"status": "processing"}, pv.NOT_SUCCEEDED),
            "partly refunded": ({"latest_charge": {"refunded": False, "amount_refunded": 100, "disputed": False}},
                                pv.REFUNDED),
            "disputed": ({"latest_charge": {"refunded": False, "amount_refunded": 0, "disputed": True}},
                         pv.DISPUTED),
            "names another order": ({"metadata": {"order_ref": "CHK-OTHER"}}, pv.ORDER_MISMATCH),
            "charge not visible": ({"latest_charge": "ch_1"}, pv.CHARGE_UNKNOWN),
        }
        for n, (label, (changes, code)) in enumerate(cases.items(), start=1):
            with self.subTest(label):
                payment = payment_with_intent(n)
                self.stripe_says(payment, **changes)
                self.webhook(f"pi_{n}", payment.order_ref, event_id=f"evt_{n}")
                payment.refresh_from_db()
                self.assertEqual(payment.status, CheckoutPayment.STATUS_PENDING)
                self.assertFalse(payment.processed)
                self.assertTrue(payment.payment_check_error.startswith(code), payment.payment_check_error)
        self.assertEqual(self.transatel.activations, [])
        self.assertEqual(SimCartOrder.objects.count(), 0)

    @override_settings(STRIPE_SECRET_KEY="sk_live_dummy")
    def test_test_mode_payment_never_pays_a_live_order(self):
        payment = payment_with_intent()
        self.stripe_says(payment, livemode=False)
        self.webhook("pi_1", payment.order_ref)
        payment.refresh_from_db()
        self.assertEqual(payment.status, CheckoutPayment.STATUS_PENDING)
        self.assertTrue(payment.payment_check_error.startswith(pv.MODE_MISMATCH))

    def test_pinned_payment_cannot_be_replaced(self):
        payment = payment_with_intent()
        payment = CheckoutPayment.objects.get(pk=payment.pk)
        payment.stripe_payment_intent_id = "pi_someone_elses"
        with self.assertRaises(ValueError):
            payment.save()

    def test_one_payment_cannot_pay_two_orders(self):
        payment_with_intent(1)
        with self.assertRaises(IntegrityError), transaction.atomic():
            payment_with_intent(1)
        # Blank (no intent yet) is not counted.
        payment_with_intent(2, stripe_payment_intent_id="")
        payment_with_intent(3, stripe_payment_intent_id="")

    def test_order_marked_paid_by_hand_is_not_activated_unless_stripe_agrees(self):
        add_stock()
        payment = payment_with_intent(status=CheckoutPayment.STATUS_PAID, processed=True,
                                      sim_status=CheckoutPayment.SIM_PENDING)
        self.stripe_says(payment, status="requires_payment_method")
        self.assertEqual(sim_fulfilment.fulfil_payment(payment.pk), CheckoutPayment.SIM_REVIEW)
        payment.refresh_from_db()
        self.assertEqual(payment.sim_status, CheckoutPayment.SIM_REVIEW)
        self.assertIn("Payment check failed", payment.sim_last_error)
        self.assertEqual(self.transatel.activations, [])

    def test_refund_before_activation_stops_it(self):
        add_stock()
        payment = payment_with_intent(status=CheckoutPayment.STATUS_PAID, processed=True,
                                      sim_status=CheckoutPayment.SIM_PENDING)
        self.stripe_says(payment, latest_charge={"refunded": True, "amount_refunded": 1499, "disputed": False})
        sim_fulfilment.fulfil_payment(payment.pk)
        payment.refresh_from_db()
        self.assertEqual(payment.sim_status, CheckoutPayment.SIM_REVIEW)
        self.assertEqual(self.transatel.activations, [])
        self.assertEqual(Sim.objects.get().inventory, Sim.Inventory.IN_STOCK)


# ── SEC-02: one order, one activation, no replays ───────────────────────

class WebhookIntegrityTests(G1Base):

    def test_replayed_event_is_ignored(self):
        add_stock(2)
        payment = payment_with_intent()
        self.stripe_says(payment)
        self.webhook("pi_1", payment.order_ref, event_id="evt_same")
        res = self.webhook("pi_1", payment.order_ref, event_id="evt_same")
        self.assertTrue(res.json().get("duplicate"))
        self.assertEqual(StripeWebhookEvent.objects.filter(event_id="evt_same").count(), 1)
        self.assertEqual(len(self.transatel.activations), 1)

    def test_webhook_and_safety_job_together_make_one_order(self):
        add_stock(2)
        payment = payment_with_intent()
        self.stripe_says(payment)
        self.age(payment)
        self.webhook("pi_1", payment.order_ref, event_id="evt_a")
        self.webhook("pi_1", payment.order_ref, event_id="evt_b")  # a second, distinct delivery
        self.safety_job()
        self.assertEqual(SimCartOrder.objects.count(), 1)
        self.assertEqual(len(self.transatel.activations), 1)

    def test_unsigned_webhook_is_rejected(self):
        payment = payment_with_intent()
        self.stripe_says(payment)
        with mock.patch("apps.orders.views.stripe.Webhook.construct_event",
                        side_effect=stripe.error.SignatureVerificationError("bad", "sig")):
            res = self.client.post(WEBHOOK, data=b"{}", content_type="application/json",
                                   HTTP_STRIPE_SIGNATURE="t=1,v1=forged")
        self.assertEqual(res.status_code, 400)
        payment.refresh_from_db()
        self.assertEqual(payment.status, CheckoutPayment.STATUS_PENDING)

    def test_stripe_unreachable_asks_for_a_retry_then_succeeds(self):
        add_stock()
        payment = payment_with_intent()
        self.stripe_says(payment)
        self.stripe_down = True
        self.assertEqual(self.webhook("pi_1", payment.order_ref).status_code, 503)
        self.assertFalse(StripeWebhookEvent.objects.exists())  # Stripe will redeliver it
        self.stripe_down = False
        self.assertEqual(self.webhook("pi_1", payment.order_ref).status_code, 200)
        payment.refresh_from_db()
        self.assertEqual(payment.sim_status, CheckoutPayment.SIM_DONE)

    def test_late_failure_event_does_not_undo_a_paid_order(self):
        add_stock()
        payment = payment_with_intent()
        self.stripe_says(payment)
        self.webhook("pi_1", payment.order_ref, event_id="evt_ok")
        self.webhook("pi_1", payment.order_ref, event_id="evt_late", etype="payment_intent.payment_failed")
        payment.refresh_from_db()
        self.assertEqual(payment.status, CheckoutPayment.STATUS_PAID)

    def test_safety_job_completes_an_order_whose_webhook_was_missed(self):
        add_stock()
        paid = payment_with_intent(1)
        unpaid = payment_with_intent(2)
        too_new = payment_with_intent(3)
        self.stripe_says(paid)
        self.stripe_says(unpaid, status="requires_payment_method")
        self.stripe_says(too_new)
        self.age(paid)
        self.age(unpaid)
        out = self.safety_job()
        self.assertIn(f"{paid.order_ref}: paid", out)
        for p in (paid, unpaid, too_new):
            p.refresh_from_db()
        self.assertEqual(paid.sim_status, CheckoutPayment.SIM_DONE)
        self.assertEqual(unpaid.status, CheckoutPayment.STATUS_PENDING)
        self.assertEqual(too_new.status, CheckoutPayment.STATUS_PENDING)  # left for the webhook
        self.assertEqual(len(self.transatel.activations), 1)


# ── SEC-04: the supplier-write switch ───────────────────────────────────

class FakeClient:
    def __init__(self):
        self.calls = []

    def get(self, endpoint, params=None):
        self.calls.append(("GET", endpoint))
        return {"data": {"status": "Available"}}

    def post(self, endpoint, data=None):
        self.calls.append(("POST", endpoint))
        return {"data": {"transactionId": "TX"}}

    def put(self, endpoint, data=None):
        self.calls.append(("PUT", endpoint))
        return {"data": {}}


def real_service(purpose="purchase"):
    config = SimpleNamespace(rate_plan="RP", group="G", default_country_of_residence="GB")
    client = FakeClient()
    return TransatelService(client=client, config=config, purpose=purpose), client


class SupplierSwitchTests(G1Base):

    def switch_off(self):
        supplier_switch.set_switch("purchase", False, reason="Tests: purchase writes off")

    def test_switch_is_created_off_by_the_migration(self):
        switch = SupplierWriteSwitch.objects.get(journey="purchase")
        first = switch.changes.order_by("pk").first()
        self.assertFalse(first.enabled)
        self.assertIn("Created OFF", first.reason)

    def test_paid_order_is_held_while_off_and_nothing_is_touched(self):
        add_stock()
        self.switch_off()
        payment = payment_with_intent()
        self.stripe_says(payment)
        self.webhook("pi_1", payment.order_ref)
        payment.refresh_from_db()
        self.assertEqual(payment.status, CheckoutPayment.STATUS_PAID)  # the money is recorded
        self.assertEqual(payment.sim_status, CheckoutPayment.SIM_HELD)
        self.assertEqual(payment.sim_attempts, 0)
        self.assertEqual(self.transatel.activations, [])
        self.assertEqual(Sim.objects.get().inventory, Sim.Inventory.IN_STOCK)
        self.assertFalse(Order.objects.exists())

    def test_reconcile_leaves_held_orders_while_off_and_runs_them_when_on(self):
        add_stock()
        self.switch_off()
        payment = payment_with_intent()
        self.stripe_says(payment)
        self.webhook("pi_1", payment.order_ref)
        call_command("reconcile_sim_orders", stdout=StringIO())
        self.assertEqual(self.transatel.activations, [])

        supplier_switch.set_switch("purchase", True, reason="Tests: back on after checks")
        with self.captureOnCommitCallbacks(execute=True):
            call_command("reconcile_sim_orders", stdout=StringIO())
        payment.refresh_from_db()
        self.assertEqual(payment.sim_status, CheckoutPayment.SIM_DONE)

    def test_missing_switch_means_off(self):
        SupplierWriteSwitchChange.objects.all().delete()
        SupplierWriteSwitch.objects.all().delete()
        self.assertFalse(supplier_switch.writes_allowed("purchase"))

    def test_unreadable_switch_means_off(self):
        with mock.patch("apps.sims.models.SupplierWriteSwitch.objects.filter", side_effect=RuntimeError("db down")):
            self.assertFalse(supplier_switch.writes_allowed("purchase"))

    def test_transatel_writes_blocked_at_the_adapter_reads_allowed(self):
        self.switch_off()
        service, client = real_service()
        service.get_subscriber_by_serial("SN1")
        for call in (
            lambda: service.activate_subscriber("SN1", "PKG", "REF"),
            lambda: service.modify_subscriber_add_package("SN1", "PKG", "REF"),
            lambda: service.update_subscriber_contact("SN1", {}),
            lambda: service.request_uk_port_in("SN1", "447000000000", "PAC", "ABC123456"),
            lambda: service.activate_order_sim("SN1", "PKG", "REF"),
        ):
            with self.assertRaises(SupplierWritesBlocked):
                call()
        self.assertTrue(all(method == "GET" for method, _ in client.calls))

    def test_transatel_writes_pass_when_on(self):
        service, client = real_service()
        service.activate_subscriber("SN1", "PKG", "REF")
        self.assertIn("POST", [method for method, _ in client.calls])

    def test_unknown_purpose_is_never_allowed(self):
        service, client = real_service(purpose="something-new")
        with self.assertRaises(SupplierWritesBlocked):
            service.activate_subscriber("SN1", "PKG", "REF")
        self.assertEqual(client.calls, [])

    def test_add_a_number_follows_its_own_flag_not_the_purchase_switch(self):
        self.switch_off()
        service, _ = real_service(purpose="add_line")
        with override_settings(ADD_LINE_SUPPLIER_WRITES_ENABLED=True):
            service.activate_subscriber("SN1", "PKG", "REF")
        with override_settings(ADD_LINE_SUPPLIER_WRITES_ENABLED=False), self.assertRaises(SupplierWritesBlocked):
            service.activate_subscriber("SN1", "PKG", "REF")

    def test_staff_manual_order_is_refused_while_off(self):
        add_stock()
        self.switch_off()
        client = APIClient()
        client.force_authenticate(User.objects.create_user("staff", "s@example.com", "pw", is_staff=True))
        res = client.post("/api/v1/sims/sim-orders/", {
            "order_reference": "MANUAL-1", "email": "buyer@example.com", "country_code": "UK",
            "items": [{"simType": "esim", "transatelID": "TSL_UK_DATA_10GB", "quantity": 1}],
        }, format="json")
        self.assertEqual(res.status_code, 503)
        self.assertEqual(res.json()["code"], "SUPPLIER_WRITES_OFF")
        self.assertEqual(self.transatel.activations, [])
        self.assertFalse(Order.objects.filter(order_reference="MANUAL-1").exists())

    def test_reason_is_required(self):
        with self.assertRaises(supplier_switch.SwitchChangeError):
            supplier_switch.set_switch("purchase", True, reason="ok")


class SupplierSwitchAdminTests(G1Base):

    def setUp(self):
        super().setUp()
        supplier_switch.set_switch("purchase", False, reason="Tests: start from off")
        self.switch = SupplierWriteSwitch.objects.get(journey="purchase")
        self.url = reverse("admin:sims_supplierwriteswitch_change", args=[self.switch.pk])

    def staff(self, *perms):
        user = User.objects.create_user("ops.lead", "ops@example.com", "pw", is_staff=True)
        for codename in perms:
            user.user_permissions.add(Permission.objects.get(codename=codename))
        self.client.force_login(user)
        return user

    def post_form(self, **fields):
        page = self.client.get(self.url)
        data = {}
        for inline in page.context["inline_admin_formsets"]:
            formset = inline.formset
            management = formset.management_form
            for name in management.fields:
                data[management.add_prefix(name)] = management.initial.get(name, management[name].value())
            for form in formset.forms:
                for name in form.fields:
                    value = form.initial.get(name)
                    if value is not None:
                        data[form.add_prefix(name)] = getattr(value, "pk", value)
        data.update(fields)
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(self.url, data)

    def test_named_person_switches_on_with_a_reason_and_held_orders_go(self):
        add_stock()
        payment = payment_with_intent()
        self.stripe_says(payment)
        self.webhook("pi_1", payment.order_ref)
        payment.refresh_from_db()
        self.assertEqual(payment.sim_status, CheckoutPayment.SIM_HELD)

        user = self.staff("view_supplierwriteswitch", "change_supplierwriteswitch")
        res = self.post_form(enabled="on", change_reason="G1 live checks passed; approved by Head of Security",
                             change_reference="U4-INC-001")
        self.assertEqual(res.status_code, 302, getattr(res, "context", None) and res.context.get("errors"))

        self.switch.refresh_from_db()
        self.assertTrue(self.switch.enabled)
        change = self.switch.changes.order_by("-pk").first()
        self.assertEqual((change.previous, change.enabled), (False, True))
        self.assertEqual(change.changed_by, user)
        self.assertEqual(change.changed_by_name, "ops.lead")
        self.assertEqual(change.reference, "U4-INC-001")
        self.assertIn("Head of Security", change.reason)

        payment.refresh_from_db()
        self.assertEqual(payment.sim_status, CheckoutPayment.SIM_DONE)
        self.assertEqual(len(self.transatel.activations), 1)

    def test_no_reason_no_change(self):
        self.staff("view_supplierwriteswitch", "change_supplierwriteswitch")
        res = self.post_form(enabled="on", change_reason="")
        self.assertEqual(res.status_code, 200)  # form shown again with the error
        self.switch.refresh_from_db()
        self.assertFalse(self.switch.enabled)

    def test_staff_without_the_permission_cannot_switch(self):
        self.staff("view_supplierwriteswitch")
        res = self.client.post(self.url, {"enabled": "on", "change_reason": "trying to switch it on"})
        self.assertEqual(res.status_code, 403)
        self.switch.refresh_from_db()
        self.assertFalse(self.switch.enabled)

    def test_switches_cannot_be_added_or_deleted_and_history_is_read_only(self):
        self.client.force_login(User.objects.create_superuser("root", "r@example.com", "pw"))
        self.assertEqual(self.client.get(reverse("admin:sims_supplierwriteswitch_add")).status_code, 403)
        self.assertEqual(self.client.get(
            reverse("admin:sims_supplierwriteswitch_delete", args=[self.switch.pk])).status_code, 403)
        change = self.switch.changes.first()
        self.assertEqual(self.client.post(
            reverse("admin:sims_supplierwriteswitchchange_delete", args=[change.pk]), {"post": "yes"}).status_code, 403)
        self.assertTrue(SupplierWriteSwitchChange.objects.filter(pk=change.pk).exists())
