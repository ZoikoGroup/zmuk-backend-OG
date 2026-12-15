"""Staff API (/api/v1/returns/staff/): auth, permissions, separation of duties, error shapes,
and a full assisted return → refund walk-through."""

from datetime import timedelta
from unittest import mock

from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from apps.inventory import services as inventory
from apps.orders import payment_verification as pv
from apps.returns.models import ReturnCase, ReturnIntake
from apps.returns.tests.helpers import device_order, staff
from apps.returns.tests.test_refunds import stripe_refund
from apps.shipments.models import DeliveryEvidence

BASE = "/api/v1/returns/staff/"


def client_for(user=None):
    c = APIClient()
    if user is not None:
        c.force_authenticate(user)
    return c


@override_settings(RETURNS_REFUND_RECORDING_ENABLED=True, RETURNS_STAFF_API_ENABLED=True,
                   STRIPE_SECRET_KEY="sk_test_dummy")
class StaffApiTests(TestCase):

    def setUp(self):
        self.agent = staff("agent", "Returns: Customer care")
        self.supervisor = staff("sup", "Returns: Customer care supervisor")
        self.assessor = staff("assessor", "Returns: Operations assessor", "Inventory: Operations")
        self.maker = staff("maker", "Returns: Finance maker")
        self.checker = staff("checker", "Returns: Finance checker")
        self.fulfil = staff("fulfil", "Fulfilment: Delivery evidence")
        self.reviewer = staff("reviewer", "Fulfilment: Evidence second reviewer")
        self.payment, self.items, self.variant = device_order(quantity=1)
        self.item = self.items[0]
        self.stripe = {}
        patcher = mock.patch("apps.orders.payment_verification.retrieve_refund",
                             side_effect=lambda rid: dict(self.stripe[rid]))
        patcher.start()
        self.addCleanup(patcher.stop)

    # ── auth and permissions ──

    def test_flag_off_hides_every_staff_endpoint_even_from_superusers(self):
        from django.contrib.auth.models import User
        root = User.objects.create_superuser("root", "root@zoiko.test", "pw")
        with override_settings(RETURNS_STAFF_API_ENABLED=False):
            for method, url in (("get", "cases/"), ("get", "manual-refunds/"), ("get", "stock/"),
                                ("post", "intakes/"), ("get", f"orders/{self.payment.order_ref}/")):
                res = getattr(client_for(root), method)(BASE + url, {}, format="json")
                self.assertEqual(res.status_code, 404, url)
            self.assertEqual(client_for().get(BASE + "cases/").status_code, 404)  # anonymous too
        self.assertEqual(client_for(root).get(BASE + "cases/").status_code, 200)  # on → works
        self.assertEqual(ReturnIntake.objects.count(), 0)

    def test_anonymous_and_non_staff_are_refused(self):
        self.assertEqual(client_for().get(BASE + "cases/").status_code, 401)
        from django.contrib.auth.models import User
        customer = User.objects.create_user("cust", "c@example.com", "pw")
        self.assertEqual(client_for(customer).get(BASE + "cases/").status_code, 403)

    def test_staff_without_the_permission_are_refused(self):
        nobody = staff("nobody")
        self.assertEqual(client_for(nobody).get(BASE + "cases/").status_code, 403)
        res = client_for(self.fulfil).post(BASE + "intakes/", {
            "received_at": timezone.now().isoformat(), "channel": "email", "notice_kind": "fault",
            "customer_words": "Broken"}, format="json")
        self.assertEqual(res.status_code, 403)
        self.assertEqual(res.json()["code"], "NOT_AUTHORISED")

    def test_error_shapes(self):
        c = client_for(self.agent)
        self.assertEqual(c.get(BASE + "cases/RET-NOPE/").status_code, 404)
        bad = c.post(BASE + "intakes/", {"channel": "email"}, format="json")
        self.assertEqual(bad.status_code, 400)
        self.assertEqual(bad.json()["field"], "received_at")

    # ── the full assisted journey ──

    def notice(self, received_at=None):
        res = client_for(self.agent).post(BASE + "intakes/", {
            "received_at": (received_at or timezone.now() - timedelta(days=1)).isoformat(), "channel": "phone",
            "notice_kind": "fault", "customer_words": "The phone won't charge.",
            "claimed_order_ref": self.payment.order_ref}, format="json")
        self.assertEqual(res.status_code, 201, res.content)
        return res.json()

    def verified_notice(self):
        notice = self.notice()
        ref = notice["reference"]
        proposal = {"order_ref": self.payment.order_ref, "evidence": "Photo ID matched; call-back to order phone",
                    "evidence_facts": ["photo_id", "callback_order_phone"], "reason_code": "INBOX_INACCESSIBLE"}
        res = client_for(self.agent).post(BASE + f"intakes/{ref}/assisted-verification/", proposal, format="json")
        self.assertEqual(res.status_code, 200, res.content)
        self.assertTrue(res.json()["awaiting_supervisor"])
        return ref

    def test_assisted_verification_needs_a_different_supervisor(self):
        ref = self.notice()["reference"]
        low = client_for(self.agent).post(BASE + f"intakes/{ref}/assisted-verification/", {
            "order_ref": self.payment.order_ref, "evidence": "x", "evidence_facts": ["postcode", "card_last4"],
            "reason_code": "INBOX_INACCESSIBLE"}, format="json")
        self.assertEqual(low.json()["code"], "LOW_ASSURANCE")
        ref = self.verified_notice()
        both = staff("both", "Returns: Customer care", "Returns: Customer care supervisor")
        # The agent can't approve their own proposal even with supervisor rights.
        ReturnIntake.objects.filter(reference=ref).update(proposed_by=both)
        self.assertEqual(client_for(both).post(BASE + f"intakes/{ref}/assisted-verification/decision/",
                                               {"approve": True}, format="json").json()["code"],
                         "SUPERVISOR_REQUIRED")
        res = client_for(self.supervisor).post(BASE + f"intakes/{ref}/assisted-verification/decision/",
                                               {"approve": True}, format="json")
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(res.json()["verification"], "assisted")
        self.assertEqual(res.json()["order_ref"], self.payment.order_ref)

    def test_assisted_return_to_refund_end_to_end(self):
        ref = self.verified_notice()
        client_for(self.supervisor).post(BASE + f"intakes/{ref}/assisted-verification/decision/",
                                         {"approve": True}, format="json")

        # Customer care opens the case from the verified notice (notice time kept).
        res = client_for(self.agent).post(BASE + "cases/", {
            "order_ref": self.payment.order_ref, "intake_reference": ref, "reason": "faulty",
            "requested_remedy": "refund", "items": [{"order_item_id": self.item.pk, "quantity": 1}]},
            format="json", HTTP_IDEMPOTENCY_KEY="k-1")
        self.assertEqual(res.status_code, 201, res.content)
        case = res.json()
        self.assertEqual(case["channel"], "assisted")
        again = client_for(self.agent).post(BASE + "cases/", {
            "order_ref": self.payment.order_ref, "intake_reference": ref, "reason": "faulty",
            "items": [{"order_item_id": self.item.pk, "quantity": 1}]}, format="json", HTTP_IDEMPOTENCY_KEY="k-1")
        self.assertEqual(again.json()["reference"], case["reference"])
        cref = case["reference"]
        url = BASE + f"cases/{cref}/"

        a = client_for(self.assessor)
        # Stale version → 409
        stale = a.post(url + "transition/", {"to": "review", "expected_version": 99}, format="json")
        self.assertEqual((stale.status_code, stale.json()["code"]), (409, "STALE"))
        self.assertEqual(a.post(url + "transition/", {"to": "review"}, format="json").status_code, 200)
        self.assertEqual(a.post(url + "logistics/", {"to": "received"}, format="json").json()["status"], "received")
        self.assertEqual(a.post(url + "entitlement/", {"decision": "upheld", "remedy": "refund"},
                                format="json").status_code, 200)
        a.post(url + "transition/", {"to": "assessed"}, format="json")
        body = a.post(url + "transition/", {"to": "refund"}, format="json").json()
        self.assertEqual(body["status"], "refund")
        ri = body["items"][0]
        self.assertEqual(ri["suggested_refund_pence"], 19900)

        # Finance maker → checker → record the manual Stripe refund.
        alloc = client_for(self.maker).post(url + "refund-allocations/", {
            "basis": "Full price paid", "lines": [{"return_item_id": ri["id"], "order_item_id": self.item.pk,
                                                   "amount_pence": 19900}]}, format="json")
        self.assertEqual(alloc.status_code, 200, alloc.content)
        alloc_id = alloc.json()["refund_allocations"][0]["id"]
        self.assertEqual(client_for(self.maker).post(BASE + f"refund-allocations/{alloc_id}/approve/", {},
                                                     format="json").status_code, 403)  # no checker permission
        self.assertEqual(client_for(self.checker).post(BASE + f"refund-allocations/{alloc_id}/approve/",
                                                       {"note": "ok"}, format="json").status_code, 200)
        with mock.patch("apps.orders.payment_verification.retrieve_refund",
                        side_effect=pv.StripeUnavailable("down")):
            down = client_for(self.maker).post(url + "stripe-refunds/", {"refund_id": "re_1",
                                                                          "allocation_ids": [alloc_id]}, format="json")
        self.assertEqual(down.status_code, 503)
        self.stripe["re_1"] = stripe_refund(self.payment, 19900)
        rec = client_for(self.maker).post(url + "stripe-refunds/", {"refund_id": "re_1",
                                                                     "allocation_ids": [alloc_id]}, format="json")
        self.assertEqual(rec.status_code, 200, rec.content)
        self.assertEqual(rec.json()["financial_status"], "succeeded")
        closed = a.post(url + "transition/", {"to": "closed"}, format="json").json()
        self.assertEqual(closed["status"], "closed")
        kinds = [e["kind"] for e in closed["events"]]
        for kind in ("created", "status", "logistics", "entitlement", "refund_proposed", "refund_approved",
                     "refund_recorded"):
            self.assertIn(kind, kinds)

    def test_queue_lists_and_filters(self):
        ref = self.verified_notice()
        client_for(self.supervisor).post(BASE + f"intakes/{ref}/assisted-verification/decision/",
                                         {"approve": True}, format="json")
        client_for(self.agent).post(BASE + "cases/", {
            "order_ref": self.payment.order_ref, "intake_reference": ref, "reason": "faulty",
            "items": [{"order_item_id": self.item.pk, "quantity": 1}]}, format="json")
        res = client_for(self.assessor).get(BASE + "cases/?open=1&status=requested")
        self.assertEqual(res.json()["count"], 1)
        self.assertEqual(client_for(self.assessor).get(BASE + "cases/?status=closed").json()["count"], 0)
        intakes = client_for(self.agent).get(BASE + "intakes/").json()
        self.assertEqual(intakes["count"], 1)
        self.assertNotIn("customer_words", intakes["results"][0])  # list view is minimal

    # ── shipments and evidence ──

    def test_shipment_evidence_and_second_review(self):
        f = client_for(self.fulfil)
        res = f.post(BASE + f"orders/{self.payment.order_ref}/shipments/", {
            "carrier": "RM", "tracking_reference": "TRK1",
            "items": [{"order_item_id": self.item.pk, "quantity": 1}]}, format="json")
        self.assertEqual(res.status_code, 201, res.content)
        shipment_id = res.json()["id"]
        res = f.post(BASE + f"shipments/{shipment_id}/evidence/", {
            "kind": "delivered", "source": "staff_entry",
            "occurred_at": (timezone.now() - timedelta(days=10)).isoformat()}, format="json")
        self.assertEqual(res.status_code, 201, res.content)
        ev = res.json()["evidence"][0]
        self.assertEqual((ev["confidence"], ev["second_review"]), ("unverified", "pending"))
        pending = client_for(self.reviewer).get(BASE + "evidence/pending-review/").json()
        self.assertEqual(pending["count"], 1)
        self.assertEqual(client_for(self.reviewer).post(BASE + f"evidence/{ev['id']}/second-review/",
                                                        {"approve": True}, format="json").status_code, 400)
        ok = client_for(self.reviewer).post(BASE + f"evidence/{ev['id']}/second-review/",
                                            {"approve": True, "note": "Matches courier email"}, format="json")
        self.assertEqual(ok.json()["second_review"], "approved")
        order = client_for(self.assessor).get(BASE + f"orders/{self.payment.order_ref}/").json()
        self.assertEqual(order["items"][0]["delivery"]["state"], "unverified")
        self.assertEqual(len(order["shipments"]), 1)

    def test_order_item_review_only_changes_review_fields(self):
        res = client_for(self.maker).post(BASE + f"order-items/{self.item.pk}/review/",
                                          {"review_status": "confirmed", "note": "Checked against Stripe",
                                           "paid_pence": 1}, format="json")
        self.assertEqual(res.status_code, 200, res.content)
        self.item.refresh_from_db()
        self.assertEqual((self.item.review_status, self.item.paid_pence), ("confirmed", 19900))
        self.assertEqual(client_for(self.checker).post(BASE + f"order-items/{self.item.pk}/review/",
                                                       {"review_status": "ok", "note": "x"},
                                                       format="json").status_code, 403)

    # ── stock ──

    def test_stock_opening_verification_and_quarantine(self):
        fin = staff("fin", "Inventory: Finance verifier")
        url = BASE + f"stock/{self.variant.pk}/"
        res = client_for(self.assessor).post(url + "opening/", {"quantity": 4, "source_ref": "Count 14 Dec"},
                                             format="json")
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(client_for(self.assessor).post(url + "verify-opening/", {}, format="json").status_code, 403)
        self.assertIsNotNone(client_for(fin).post(url + "verify-opening/", {}, format="json")
                             .json()["opening_verified_at"])
        inventory.receive_return(self.variant, 1, reference="RET-X", key="RET-X:1", actor=self.assessor)
        no_key = client_for(self.assessor).post(url + "quarantine/", {"quantity": 1, "to": "stock",
                                                                     "reason": "Inspected OK"}, format="json")
        self.assertEqual(no_key.status_code, 400)
        for _ in range(2):  # retry with the same key moves stock once
            res = client_for(self.assessor).post(url + "quarantine/", {"quantity": 1, "to": "stock",
                                                                      "reason": "Inspected OK"}, format="json",
                                                 HTTP_IDEMPOTENCY_KEY="q-1")
            self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual((res.json()["on_hand"], res.json()["quarantined"]), (5, 0))
        listing = client_for(self.assessor).get(BASE + "stock/").json()
        self.assertEqual(listing["count"], 1)
