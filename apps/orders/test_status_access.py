"""P0: checkout status lookups need the order-bound credential (Returns Addendum v1.1 Q5).

Acceptance test 02: a public CHK reference without scoped proof yields no
order, payment or customer data. During rollout, legacy (no credential)
access keeps the live page working in the old response shape; a request that
presents the credential never gets the Stripe ID.
"""

from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest import mock

from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from apps.orders import status_access
from apps.orders.models import CheckoutPayment
from apps.orders.tests import body, make_plan, plan_line

CREATE = "/api/v1/checkout/create-intent/"
CONFIRM = "/api/v1/checkout/confirm/"


def status_url(ref):
    return f"/api/v1/checkout/order-status/{ref}/"


@override_settings(STRIPE_SECRET_KEY="sk_test_dummy")
class StatusAccessTests(TestCase):

    def setUp(self):
        cache.clear()
        counter = iter(range(1, 10_000))
        patcher = mock.patch("apps.orders.views.stripe.PaymentIntent.create",
                             side_effect=lambda **kw: SimpleNamespace(id=f"pi_{next(counter)}", client_secret="cs_1"))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client = APIClient()
        plan = make_plan()
        res = self.client.post(CREATE, body([plan_line(plan, 730, "8.00")], "8.00"), format="json")
        self.assertEqual(res.status_code, 200, res.content)
        self.ref, self.token = res.json()["order_ref"], res.json()["statusToken"]

    def get(self, ref=None, token=None):
        headers = {"HTTP_X_CHECKOUT_STATUS_TOKEN": token} if token is not None else {}
        return self.client.get(status_url(ref or self.ref), **headers)

    def test_create_intent_returns_a_credential_and_stores_only_its_hash(self):
        payment = CheckoutPayment.objects.get(order_ref=self.ref)
        self.assertTrue(self.token)
        self.assertNotIn(self.token, payment.status_token_hash)
        self.assertEqual(len(payment.status_token_hash), 64)
        self.assertGreater(payment.status_token_expires_at, timezone.now())

    def test_valid_credential_gets_status_without_stripe_id(self):
        res = self.get(token=self.token)
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data["status"], "pending")
        self.assertNotIn("stripe_payment_intent_id", data)
        self.assertNotIn("pi_", res.content.decode())

    def test_wrong_credential_looks_like_an_unknown_order(self):
        wrong = self.get(token="nope")
        unknown = self.get(ref="CHK-0000000000", token=self.token)
        self.assertEqual(wrong.status_code, 404)
        self.assertEqual(wrong.json(), unknown.json())
        self.assertEqual(wrong.json(), {"found": False})

    def test_credential_of_another_order_is_refused(self):
        plan = make_plan(name="Other")
        other = self.client.post(CREATE, body([plan_line(plan, 730, "8.00")], "8.00"), format="json").json()
        self.assertEqual(self.get(ref=other["order_ref"], token=self.token).status_code, 404)
        self.assertEqual(self.get(ref=self.ref, token=other["statusToken"]).status_code, 404)

    def test_expired_credential_is_refused(self):
        CheckoutPayment.objects.filter(order_ref=self.ref).update(
            status_token_expires_at=timezone.now() - timedelta(seconds=1))
        self.assertEqual(self.get(token=self.token).status_code, 404)

    @override_settings(CHECKOUT_STATUS_LEGACY_ACCESS_ENABLED=True)
    def test_rollout_legacy_access_answers_in_the_old_shape(self):
        # Unchanged for the live page until the frontend sends the credential:
        # it uses the Stripe ID to decide whether to call checkout/confirm/.
        res = self.get()
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(list(data), ["found", "order_ref", "status", "processed", "stripe_payment_intent_id",
                                      "sim_status"])
        self.assertEqual(data["stripe_payment_intent_id"],
                         CheckoutPayment.objects.get(order_ref=self.ref).stripe_payment_intent_id)

    @override_settings(CHECKOUT_STATUS_LEGACY_ACCESS_ENABLED=False)
    def test_after_rollout_reference_only_lookup_yields_nothing(self):
        res = self.get()
        self.assertEqual(res.status_code, 404)
        self.assertEqual(res.json(), {"found": False})
        confirm = self.client.post(CONFIRM, {"order_ref": self.ref}, format="json")
        self.assertEqual(confirm.status_code, 404)
        self.assertNotIn("status", confirm.json())

    @override_settings(CHECKOUT_STATUS_LEGACY_ACCESS_ENABLED=False)
    def test_confirm_accepts_header_or_body_credential(self):
        by_header = self.client.post(CONFIRM, {"order_ref": self.ref}, format="json",
                                     HTTP_X_CHECKOUT_STATUS_TOKEN=self.token)
        by_body = self.client.post(CONFIRM, {"order_ref": self.ref, "status_token": self.token}, format="json")
        self.assertEqual(by_header.status_code, 200)
        self.assertEqual(by_body.status_code, 200)
        self.assertEqual(by_body.json()["order_ref"], self.ref)

    def test_credential_in_url_query_is_not_accepted(self):
        with override_settings(CHECKOUT_STATUS_LEGACY_ACCESS_ENABLED=False):
            res = self.client.get(status_url(self.ref) + f"?status_token={self.token}")
        self.assertEqual(res.status_code, 404)

    def test_valid_is_constant_shape(self):
        payment = CheckoutPayment.objects.get(order_ref=self.ref)
        self.assertTrue(status_access.valid(payment, self.token))
        self.assertFalse(status_access.valid(payment, ""))
        self.assertFalse(status_access.valid(payment, self.token + "x"))
