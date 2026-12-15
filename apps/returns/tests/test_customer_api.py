"""B12 customer endpoints: guest link + order-scoped session, and My Zoiko."""

import re
from datetime import timedelta
from io import StringIO
from urllib.parse import unquote

from django.contrib.auth.models import User
from django.core import mail
from django.core.cache import cache
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient

from apps.returns.models import ReturnAccessLink, ReturnCase, ReturnGuestSession
from apps.returns.services import cases
from apps.returns.services import guest_access as guest

from .helpers import device_order, staff

UA = "Mozilla/5.0 test"
XHR = {"HTTP_X_REQUESTED_WITH": "XMLHttpRequest"}
G = "/api/v1/returns/guest/"
A = "/api/v1/returns/account/"
EN, S = ReturnCase.Entitlement, ReturnCase.Status


@override_settings(RETURNS_SELF_SERVICE_ENABLED=True, FRONTEND_URL="https://www.zoiko.test",
                   CORS_ALLOWED_ORIGINS=["https://www.zoiko.test"])
class GuestTests(TestCase):
    def setUp(self):
        cache.clear()
        self.payment, self.items, _ = device_order(quantity=2)
        self.client = APIClient(HTTP_USER_AGENT=UA)

    def ask(self, ref=None, email="buyer@example.com", client=None):
        return (client or self.client).post(f"{G}link/", {"order_ref": ref or self.payment.order_ref,
                                                          "email": email}, format="json", **XHR)

    def token_from_mail(self, index=-1):
        return unquote(re.search(r"return_link=([^\s\"&]+)", mail.outbox[index].body).group(1))

    def sign_in(self):
        self.ask()
        res = self.client.post(f"{G}session/", {"token": self.token_from_mail()}, format="json", **XHR)
        self.assertEqual(res.status_code, 201, res.data)
        return res

    def open_return(self, key="k1", qty=1):
        return self.client.post(f"{G}returns/", {"reason": "faulty", "items": [
            {"order_item_id": self.items[0].pk, "quantity": qty}]}, format="json",
            HTTP_IDEMPOTENCY_KEY=key, **XHR)

    # ── flag & link request ──

    @override_settings(RETURNS_SELF_SERVICE_ENABLED=False)
    def test_flag_off_is_404(self):
        self.assertEqual(self.ask().status_code, 404)
        self.assertEqual(self.client.get(f"{G}order/").status_code, 404)
        self.assertEqual(len(mail.outbox), 0)

    def test_same_reply_whether_or_not_details_match(self):
        good, wrong_email, wrong_ref = self.ask(), self.ask(email="x@evil.test"), self.ask(ref="CHK-NOPE")
        self.assertEqual({good.status_code, wrong_email.status_code, wrong_ref.status_code}, {202})
        self.assertEqual(good.data, wrong_email.data)
        self.assertEqual(good.data, wrong_ref.data)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["buyer@example.com"])  # the ORDER's email, only

    def test_email_matching_ignores_case_but_sends_to_stored_address(self):
        self.ask(email="  BUYER@Example.COM ")
        self.assertEqual(mail.outbox[0].to, ["buyer@example.com"])

    def test_unpaid_order_gets_no_link(self):
        self.payment.status = "pending"
        self.payment.save(update_fields=["status"])
        self.ask()
        self.assertEqual(len(mail.outbox), 0)

    def test_per_order_hourly_limit(self):
        for _ in range(5):
            self.assertEqual(self.ask().status_code, 202)
        self.assertEqual(len(mail.outbox), 3)
        self.assertEqual(ReturnAccessLink.objects.count(), 3)

    def test_link_request_needs_xhr_header_and_allowed_origin(self):
        res = self.client.post(f"{G}link/", {"order_ref": self.payment.order_ref, "email": "buyer@example.com"},
                               format="json")
        self.assertEqual(res.status_code, 403)
        res = self.client.post(f"{G}link/", {"order_ref": self.payment.order_ref, "email": "buyer@example.com"},
                               format="json", HTTP_ORIGIN="https://evil.test", **XHR)
        self.assertEqual(res.status_code, 403)
        self.assertEqual(len(mail.outbox), 0)

    def test_link_url_points_at_frontend(self):
        self.ask()
        self.assertIn("https://www.zoiko.test/returns-refunds-repairs?return_link=", mail.outbox[0].body)

    # ── redeeming ──

    def test_link_is_single_use_and_revokes_older_links(self):
        self.ask()
        self.ask()
        older, newer = self.token_from_mail(0), self.token_from_mail(1)
        res = self.client.post(f"{G}session/", {"token": newer}, format="json", **XHR)
        self.assertEqual(res.status_code, 201)
        self.assertEqual(res.data["order"]["order_ref"], self.payment.order_ref)
        self.assertEqual(res.data["order"]["email"], "b****@example.com")
        cookie = res.cookies[guest.cookie_name()]
        self.assertTrue(cookie["httponly"])
        self.assertTrue(cookie["secure"])
        self.assertEqual(cookie["samesite"], "Strict")
        again = self.client.post(f"{G}session/", {"token": newer}, format="json", **XHR)
        self.assertEqual((again.status_code, again.data["code"]), (410, "LINK_USED"))
        old = self.client.post(f"{G}session/", {"token": older}, format="json", **XHR)
        self.assertEqual((old.status_code, old.data["code"]), (404, "INVALID_LINK"))

    def test_expired_and_unknown_links(self):
        self.ask()
        ReturnAccessLink.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
        res = self.client.post(f"{G}session/", {"token": self.token_from_mail()}, format="json", **XHR)
        self.assertEqual((res.status_code, res.data["code"]), (410, "LINK_EXPIRED"))
        res = self.client.post(f"{G}session/", {"token": "nope"}, format="json", **XHR)
        self.assertEqual(res.status_code, 404)

    def test_token_hash_only_is_stored(self):
        self.ask()
        raw = self.token_from_mail()
        self.assertFalse(ReturnAccessLink.objects.filter(token_hash=raw).exists())
        res =self.client.post(f"{G}session/", {"token": raw}, format="json", **XHR)
        secret = res.cookies[guest.cookie_name()].value
        self.assertFalse(ReturnGuestSession.objects.filter(secret_hash=secret).exists())

    # ── session ──

    def test_no_session_is_401(self):
        self.assertEqual(self.client.get(f"{G}order/").status_code, 401)
        self.assertEqual(self.client.get(f"{G}returns/").status_code, 401)

    def test_order_view_has_no_money_or_address(self):
        self.sign_in()
        res = self.client.get(f"{G}order/")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.data["items"][0]["returnable_quantity"], 2)
        flat = str(res.data)
        for leaked in ("amount", "pence", "stripe", "pi_test", "billing", "shipping"):
            self.assertNotIn(leaked, flat)

    def test_session_bound_to_browser(self):
        self.sign_in()
        other = APIClient(HTTP_USER_AGENT="Other browser")
        other.cookies = self.client.cookies
        self.assertEqual(other.get(f"{G}order/").status_code, 401)
        self.assertEqual(self.client.get(f"{G}order/").status_code, 200)

    def test_idle_and_absolute_expiry(self):
        self.sign_in()
        ReturnGuestSession.objects.update(last_used_at=timezone.now() - timedelta(minutes=16))
        self.assertEqual(self.client.get(f"{G}order/").status_code, 401)
        ReturnGuestSession.objects.update(last_used_at=timezone.now(),
                                          expires_at=timezone.now() - timedelta(seconds=1))
        self.assertEqual(self.client.get(f"{G}order/").status_code, 401)

    def test_sign_out_revokes(self):
        self.sign_in()
        self.assertEqual(self.client.delete(f"{G}session/", **XHR).status_code, 204)
        self.assertIsNotNone(ReturnGuestSession.objects.get().revoked_at)
        self.assertEqual(self.client.get(f"{G}order/").status_code, 401)

    # ── returns ──

    def test_open_return_is_idempotent_and_customer_safe(self):
        self.sign_in()
        first = self.open_return()
        self.assertEqual(first.status_code, 201, first.data)
        again = self.open_return()
        self.assertEqual(again.data["reference"], first.data["reference"])
        self.assertEqual(ReturnCase.objects.count(), 1)
        case = ReturnCase.objects.get()
        self.assertEqual(case.channel, ReturnCase.Channel.PORTAL_GUEST)
        self.assertTrue(first.data["reference"].startswith("RET-"))
        self.assertEqual(first.data["status_label"], "We've received your request")
        self.assertEqual(first.data["refund_label"], "")
        self.assertNotIn("decided_by", first.data)
        self.assertNotIn("version", first.data)
        self.assertEqual(self.client.get(f"{G}order/").data["items"][0]["returnable_quantity"], 1)

    def test_cannot_over_return(self):
        self.sign_in()
        res = self.open_return(qty=3)
        self.assertIn(res.status_code, (400, 409))
        self.assertEqual(ReturnCase.objects.count(), 0)

    def test_write_without_xhr_header_is_refused(self):
        self.sign_in()
        res = self.client.post(f"{G}returns/", {"reason": "faulty", "items": [
            {"order_item_id": self.items[0].pk, "quantity": 1}]}, format="json")
        self.assertEqual(res.status_code, 403)

    def test_other_orders_are_invisible(self):
        other_payment, other_items, _ = device_order(sku="PH-2")
        other_case = cases.create_case(other_payment, items=[(other_items[0], 1)], reason="faulty",
                                       channel=ReturnCase.Channel.PORTAL_GUEST)
        self.sign_in()
        res = self.client.post(f"{G}returns/", {"reason": "faulty", "items": [
            {"order_item_id": other_items[0].pk, "quantity": 1}]}, format="json", HTTP_IDEMPOTENCY_KEY="x", **XHR)
        self.assertEqual((res.status_code, res.data["code"]), (400, "WRONG_ORDER"))
        self.assertEqual(self.client.get(f"{G}returns/{other_case.reference}/").status_code, 404)
        self.assertEqual(self.client.post(f"{G}returns/{other_case.reference}/withdraw/", {},
                                          format="json", **XHR).status_code, 404)
        self.assertEqual(self.client.get(f"{G}returns/").data["results"], [])

    def test_withdraw(self):
        self.sign_in()
        ref = self.open_return().data["reference"]
        res = self.client.post(f"{G}returns/{ref}/withdraw/", {}, format="json", **XHR)
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["status"], S.CLOSED)
        self.assertFalse(res.data["can_withdraw"])
        again = self.client.post(f"{G}returns/{ref}/withdraw/", {}, format="json", **XHR)
        self.assertEqual((again.status_code, again.data["code"]), (409, "TOO_LATE"))

    def test_review_of_not_upheld(self):
        assessor = staff("assessor", "Returns: Operations assessor")
        self.sign_in()
        ref = self.open_return().data["reference"]
        case = ReturnCase.objects.get(reference=ref)
        cases.decide_entitlement(case, actor=assessor, decision=EN.NOT_UPHELD, ground="NO_FAULT_FOUND",
                                 explanation="We tested it for 48 hours and found no fault.")
        cases.transition(case, S.REVIEW, actor=assessor)
        cases.transition(case, S.CLOSED_NOT_UPHELD, actor=assessor)
        view = self.client.get(f"{G}returns/{ref}/").data
        self.assertEqual(view["decision"], EN.NOT_UPHELD)
        self.assertTrue(view["can_request_review"])
        self.assertNotIn("assessor", str(view))
        no_reason = self.client.post(f"{G}returns/{ref}/review/", {}, format="json", **XHR)
        self.assertEqual(no_reason.status_code, 400)
        res = self.client.post(f"{G}returns/{ref}/review/", {"reason": "It still won't charge."},
                               format="json", **XHR)
        self.assertEqual((res.status_code, res.data["status"]), (200, S.REVIEW))

    # ── retention ──

    def test_purge_deletes_only_old_access_records(self):
        self.sign_in()
        self.ask()
        self.open_return()
        ReturnAccessLink.objects.update(expires_at=timezone.now() - timedelta(hours=25))
        ReturnGuestSession.objects.update(expires_at=timezone.now() - timedelta(hours=25))
        call_command("purge_return_access", stdout=StringIO())
        self.assertEqual((ReturnAccessLink.objects.count(), ReturnGuestSession.objects.count()), (0, 0))
        self.assertEqual(ReturnCase.objects.count(), 1)  # cases are kept


@override_settings(RETURNS_MYZOIKO_ENABLED=True)
class AccountTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user("cust", "buyer@example.com", "pw")
        self.payment, self.items, _ = device_order()
        self.payment.user = self.user
        self.payment.save(update_fields=["user"])
        self.client = APIClient()
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {Token.objects.create(user=self.user).key}")

    def test_requires_auth_and_flag(self):
        self.assertEqual(APIClient().get(f"{A}orders/").status_code, 401)
        with override_settings(RETURNS_MYZOIKO_ENABLED=False):
            self.assertEqual(self.client.get(f"{A}orders/").status_code, 404)

    def test_lists_own_orders_and_opens_return(self):
        res = self.client.get(f"{A}orders/")
        self.assertEqual([o["order_ref"] for o in res.data["results"]], [self.payment.order_ref])
        res = self.client.post(f"{A}orders/{self.payment.order_ref}/returns/", {
            "reason": "change_of_mind", "items": [{"order_item_id": self.items[0].pk, "quantity": 1}]},
            format="json", HTTP_IDEMPOTENCY_KEY="a1")
        self.assertEqual(res.status_code, 201, res.data)
        case = ReturnCase.objects.get()
        self.assertEqual((case.channel, case.customer_id), (ReturnCase.Channel.PORTAL_ACCOUNT, self.user.pk))
        self.assertEqual(len(self.client.get(f"{A}returns/").data["results"]), 1)
        ref = res.data["reference"]
        self.assertEqual(self.client.post(f"{A}returns/{ref}/withdraw/", {}, format="json").status_code, 200)

    def test_guest_order_with_same_email_is_not_linked(self):
        guest_payment, guest_items, _ = device_order(sku="PH-3")  # same email, no user
        self.assertEqual(self.client.get(f"{A}orders/{guest_payment.order_ref}/").status_code, 404)
        res = self.client.post(f"{A}orders/{guest_payment.order_ref}/returns/", {
            "reason": "faulty", "items": [{"order_item_id": guest_items[0].pk, "quantity": 1}]}, format="json")
        self.assertEqual(res.status_code, 404)
        self.assertEqual(len(self.client.get(f"{A}orders/").data["results"]), 1)

    def test_other_users_cases_are_invisible(self):
        other = User.objects.create_user("other", "o@example.com", "pw")
        payment, items, _ = device_order(sku="PH-4")
        payment.user = other
        payment.save(update_fields=["user"])
        case = cases.create_case(payment, items=[(items[0], 1)], reason="faulty",
                                 channel=ReturnCase.Channel.PORTAL_ACCOUNT, customer=other)
        self.assertEqual(self.client.get(f"{A}returns/{case.reference}/").status_code, 404)
        self.assertEqual(self.client.post(f"{A}returns/{case.reference}/withdraw/", {},
                                          format="json").status_code, 404)
