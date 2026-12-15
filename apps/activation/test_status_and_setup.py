"""Activate your SIM, Phase 1: status and set-up (CTO ZMUK-ACT-001 v1.0).

Maps to the decision's acceptance checks where noted (A02–A14).
"""

import io
import re
from datetime import timedelta
from unittest import mock

from django.contrib.auth.models import User
from django.core import mail
from django.core.cache import cache
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient

from apps.activation.models import ActivationAssistanceCase, EmailOtp, OrderAccessGrant, ServiceLiveNotice
from apps.activation.services import grants
from apps.add_line import signals
from apps.add_line.models import Line, PortRequest
from apps.orders.models import CheckoutPayment
from apps.sims.models import Sim

BASE = "/api/v1/activation/"
START, VERIFY, END = BASE + "guest/start/", BASE + "guest/verify/", BASE + "guest/end/"
STATUS, MATCH, HELP = BASE + "status/", BASE + "sim-match/", BASE + "assistance/"
EMAIL = "buyer@example.com"
ICCID = "8944110000000000011"
ICCID_2 = "8944110000000000029"
MSISDN = "447700900123"


def make_payment(*, email=EMAIL, user=None, status=CheckoutPayment.STATUS_PAID, sim_status=CheckoutPayment.SIM_DONE,
                 sim_type="psim"):
    return CheckoutPayment.objects.create(
        email=email, user=user, amount_pence=1499, status=status, sim_status=sim_status,
        payload={"cart": [{"simType": sim_type, "transatelID": "TSL_TEST", "quantity": 1, "title": "Plan"}],
                 "billingAddress": {"email": email}},
    )


def make_sim(payment, iccid=ICCID, *, esim=False, inventory=Sim.Inventory.ACTIVATED):
    return Sim.objects.create(
        iccid=iccid, serial_number=iccid, type_of_sim="eUICC" if esim else "UICC", msisdn=MSISDN,
        inventory=inventory, order_reference=payment.order_ref, activated_at=timezone.now(),
        esim_activation_code="LPA:1$smdp.example$SECRET" if esim else "",
    )


@override_settings(ACTIVATION_STATUS_ENABLED=True, ACTIVATION_EMAIL_MODE="inline",
                   ACTIVATION_SUPPLIER_READS_ENABLED=False, ACTIVATION_ESIM_SECURE_SETUP_ENABLED=False,
                   ACTIVATION_CANARY_USER_IDS="", ACTIVATION_CANARY_ORDER_REFS="")
class Base(TestCase):
    def setUp(self):
        cache.clear()
        self.client = APIClient()
        self.payment = make_payment()
        self.sim = make_sim(self.payment)

    # helpers
    def start(self, order_ref=None, email=EMAIL, **extra):
        return self.client.post(START, {"order_ref": order_ref or self.payment.order_ref, "email": email},
                                format="json", **extra)

    def last_code(self):
        return re.search(r"code is: (\d{6})", mail.outbox[-1].body).group(1)

    def verify(self, code, order_ref=None, email=EMAIL, **extra):
        return self.client.post(VERIFY, {"order_ref": order_ref or self.payment.order_ref, "email": email,
                                         "otp": code}, format="json", **extra)

    def guest_pass(self, **extra):
        self.assertEqual(self.start(**extra).status_code, 200)
        response = self.verify(self.last_code(), **extra)
        self.assertEqual(response.status_code, 200, response.data)
        return response

    def assertCode(self, response, http_status, code):
        self.assertEqual(response.status_code, http_status, getattr(response, "data", response))
        self.assertEqual(response.data["code"], code)


# ── Guest start / verify ─────────────────────────────────────────────────────


class GuestStartTests(Base):
    def test_same_reply_whatever_the_details(self):
        """A04: matching, wrong email, unknown order, unpaid order, bad format all look the same."""
        unpaid = make_payment(status=CheckoutPayment.STATUS_PENDING)
        replies = [
            self.start(),
            self.start(email="someone@example.com"),
            self.start(order_ref="CHK-0000000000"),
            self.start(order_ref=unpaid.order_ref),
            self.start(order_ref="not-a-reference"),
        ]
        self.assertEqual({r.status_code for r in replies}, {200})
        self.assertEqual(len({str(r.data) for r in replies}), 1)
        self.assertEqual(len(mail.outbox), 1)                  # only the real match got a code
        self.assertEqual(mail.outbox[0].to, [EMAIL])

    def test_code_is_tied_to_the_order(self):
        self.start()
        otp = EmailOtp.objects.get()
        self.assertEqual((otp.order_ref, otp.purpose), (self.payment.order_ref, "activation_guest"))

    def test_billing_email_also_counts_and_case_is_ignored(self):
        payment = make_payment(email="")
        payment.payload["billingAddress"]["email"] = "Billing@Example.com"
        payment.save()
        self.start(order_ref=payment.order_ref, email="billing@example.com")
        self.assertEqual(len(mail.outbox), 1)

    def test_order_without_a_sim_gets_no_code(self):
        payment = make_payment()
        payment.payload = {"cart": [{"type": "product", "title": "Case"}]}
        payment.save()
        self.start(order_ref=payment.order_ref)
        self.assertEqual(len(mail.outbox), 0)

    def test_resend_limit_is_silent(self):
        self.start()
        second = self.start()
        self.assertEqual(second.status_code, 200)
        self.assertEqual(len(mail.outbox), 1)

    @override_settings(ACTIVATION_STATUS_ENABLED=False)
    def test_switched_off(self):
        self.assertCode(self.start(), 404, "FEATURE_DISABLED")
        self.assertEqual(len(mail.outbox), 0)

    @override_settings(ACTIVATION_CANARY_ORDER_REFS="CHK-AAAAAAAAAA")
    def test_canary_excludes_other_orders_silently(self):
        response = self.start()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(mail.outbox), 0)

    def test_ip_throttle(self):
        for _ in range(10):
            self.start(order_ref="CHK-0000000000")
        self.assertCode(self.start(), 429, "RATE_LIMITED")


class GuestVerifyTests(Base):
    def test_issues_a_secure_cookie_and_never_the_secret(self):
        response = self.guest_pass()
        cookie = response.cookies[grants.cookie_name()]
        self.assertTrue(cookie.value)
        self.assertTrue(cookie["httponly"])
        self.assertTrue(cookie["secure"])
        self.assertEqual(cookie["samesite"], "Strict")
        self.assertEqual(cookie["path"], "/")
        self.assertFalse(cookie["domain"])                    # host-only on the API
        self.assertTrue(grants.cookie_name().startswith("__Host-"))
        self.assertNotIn(cookie.value, str(response.data))
        grant = OrderAccessGrant.objects.get()
        self.assertNotEqual(grant.secret_hash, cookie.value)  # only the hash is stored
        self.assertEqual(grant.order_ref, self.payment.order_ref)

    def test_code_is_used_once(self):
        """A02: replay fails."""
        self.start()
        code = self.last_code()
        self.assertEqual(self.verify(code).status_code, 200)
        self.assertCode(self.verify(code), 400, "OTP_INVALID")
        self.assertTrue(EmailOtp.objects.get().is_used)

    def test_code_for_one_order_cannot_open_another(self):
        other = make_payment()
        self.start()
        self.assertCode(self.verify(self.last_code(), order_ref=other.order_ref), 400, "OTP_INVALID")

    def test_wrong_code_and_lock(self):
        self.start()
        code = self.last_code()
        wrong = "000000" if code != "000000" else "111111"
        for _ in range(5):
            self.assertCode(self.verify(wrong), 400, "OTP_INVALID")
        self.assertCode(self.verify(code), 400, "OTP_INVALID")   # locked, looks the same
        self.assertFalse(OrderAccessGrant.objects.exists())

    def test_old_form_code_cannot_be_used(self):
        self.client.post("/api/otp/request/", {"email": EMAIL}, format="json")
        self.assertCode(self.verify(self.last_code()), 400, "OTP_INVALID")

    def test_order_no_longer_paid_gets_no_pass(self):
        self.start()
        code = self.last_code()
        CheckoutPayment.objects.filter(pk=self.payment.pk).update(status=CheckoutPayment.STATUS_FAILED)
        self.assertCode(self.verify(code), 400, "OTP_INVALID")


# ── Status ───────────────────────────────────────────────────────────────────


class GuestStatusTests(Base):
    def test_requires_a_pass_or_sign_in(self):
        self.assertCode(self.client.get(STATUS), 401, "NOT_VERIFIED")

    def test_guest_sees_coarse_status_without_identifiers(self):
        self.guest_pass()
        response = self.client.get(STATUS)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Cache-Control"], "no-store")
        order = response.data["orders"][0]
        self.assertEqual(order["order_ref"], self.payment.order_ref)
        # Accepted by Transatel but not confirmed live: never "active" (A08).
        self.assertEqual(order["state"], "NETWORK_PROCESSING")
        self.assertEqual(order["next_action"], "WAIT")
        self.assertTrue(order["create_account_to_manage"])
        body = str(response.data)
        for secret in (ICCID, ICCID[-4:], MSISDN, MSISDN[-4:], EMAIL):
            self.assertNotIn(secret, body)
        self.assertNotIn("iccid_masked", body)

    def test_pass_cannot_read_another_order(self):
        """A05."""
        other = make_payment(email="other@example.com")
        self.guest_pass()
        response = self.client.get(STATUS, {"order_ref": other.order_ref})
        self.assertEqual([o["order_ref"] for o in response.data["orders"]], [self.payment.order_ref])

    def test_expired_revoked_or_copied_pass_stops_working(self):
        """A05: expiry, ending the session and another browser all revoke access."""
        self.guest_pass(HTTP_USER_AGENT="Browser A")
        self.assertEqual(self.client.get(STATUS, HTTP_USER_AGENT="Browser A").status_code, 200)
        self.assertCode(self.client.get(STATUS, HTTP_USER_AGENT="Browser B"), 401, "NOT_VERIFIED")

        OrderAccessGrant.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
        self.assertCode(self.client.get(STATUS, HTTP_USER_AGENT="Browser A"), 401, "NOT_VERIFIED")

        OrderAccessGrant.objects.update(expires_at=timezone.now() + timedelta(minutes=5))
        ended = self.client.post(END, HTTP_USER_AGENT="Browser A")
        self.assertEqual(ended.status_code, 200)
        self.assertCode(self.client.get(STATUS, HTTP_USER_AGENT="Browser A"), 401, "NOT_VERIFIED")

    def test_states_follow_the_records(self):
        """A13: honest pending / support states."""
        self.guest_pass()

        def state():
            return self.client.get(STATUS).data["orders"][0]["state"]

        Sim.objects.all().delete()
        CheckoutPayment.objects.filter(pk=self.payment.pk).update(sim_status=CheckoutPayment.SIM_PROCESSING)
        self.assertEqual(state(), "ORDER_CONFIRMED_CHECKING")
        CheckoutPayment.objects.filter(pk=self.payment.pk).update(sim_status=CheckoutPayment.SIM_REVIEW)
        self.assertEqual(state(), "CANNOT_CONFIRM")
        CheckoutPayment.objects.filter(pk=self.payment.pk).update(sim_status=CheckoutPayment.SIM_FAILED)
        self.assertEqual(state(), "CANNOT_CONFIRM")

    @override_settings(ACTIVATION_SUPPLIER_READS_ENABLED=True)
    def test_active_only_from_a_supplier_read_and_reads_are_read_only(self):
        self.guest_pass()
        service = mock.Mock()
        service.get_subscriber_by_serial.return_value = {"status": "Active"}
        with mock.patch("apps.sims.transatel.get_service", return_value=service):
            first = self.client.get(STATUS).data["orders"][0]
            second = self.client.get(STATUS).data["orders"][0]
        self.assertEqual(first["state"], "SIM_ACTIVE")
        self.assertEqual(first["sims"][0]["source"], "supplier_read")
        self.assertEqual(second["state"], "SIM_ACTIVE")
        service.get_subscriber_by_serial.assert_called_once()   # cached
        # Nothing but the read was called: no activation, modify, swap or contact push.
        self.assertEqual([c[0] for c in service.method_calls], ["get_subscriber_by_serial"])

    @override_settings(ACTIVATION_SUPPLIER_READS_ENABLED=True)
    def test_supplier_failure_is_pending_not_active(self):
        from apps.sims.transatel import TransatelError

        self.guest_pass()
        service = mock.Mock()
        service.get_subscriber_by_serial.side_effect = TransatelError("timeout")
        with mock.patch("apps.sims.transatel.get_service", return_value=service):
            order = self.client.get(STATUS).data["orders"][0]
        self.assertEqual(order["state"], "NETWORK_PROCESSING")

    def test_security_hold(self):
        user = User.objects.create_user("owner", EMAIL, "pw")
        Line.objects.create(owner=user, sim=self.sim, status=Line.Status.ACTIVE, current_msisdn=MSISDN,
                            activated_at=timezone.now())
        self.guest_pass()
        with mock.patch("apps.sim_change.services.incidents.open_incident", return_value=object()):
            order = self.client.get(STATUS).data["orders"][0]
        self.assertEqual((order["state"], order["next_action"]), ("SECURITY_REVIEW", "CONTACT_SUPPORT"))

    @override_settings(CORS_ALLOWED_ORIGINS=["https://zoikomobile.co.uk"], CORS_ALLOW_CREDENTIALS=True)
    def test_cors_credentials_on_api_only(self):
        api = self.client.get(STATUS, HTTP_ORIGIN="https://zoikomobile.co.uk")
        self.assertEqual(api["Access-Control-Allow-Origin"], "https://zoikomobile.co.uk")
        self.assertEqual(api["Access-Control-Allow-Credentials"], "true")
        admin = self.client.get("/admin/login/", HTTP_ORIGIN="https://zoikomobile.co.uk")
        self.assertNotIn("Access-Control-Allow-Origin", admin)


class AccountStatusTests(Base):
    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user("buyer", EMAIL, "pw")
        self.payment.user = self.user
        self.payment.save()
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {Token.objects.create(user=self.user).key}")

    def test_own_orders_with_masked_identifiers(self):
        line = Line.objects.create(owner=self.user, sim=self.sim, status=Line.Status.ACTIVE, current_msisdn=MSISDN,
                                   activated_at=timezone.now(), source=Line.Source.MAIN_CHECKOUT,
                                   source_reference=self.payment.order_ref)
        PortRequest.objects.create(line=line, code_type="PAC", status=PortRequest.Status.PENDING)
        order = self.client.get(STATUS).data["orders"][0]
        sim = order["sims"][0]
        self.assertEqual(order["state"], "SIM_ACTIVE")
        self.assertEqual(sim["source"], "line")
        self.assertEqual(sim["iccid_masked"], f"…{ICCID[-4:]}")
        self.assertTrue(sim["number_masked"].endswith(MSISDN[-4:]))
        self.assertNotIn(ICCID, str(order))
        self.assertNotIn(MSISDN, str(order))
        # Number transfer reported separately; the SIM is still "active" (A08).
        self.assertEqual(sim["number_transfer"], {"type": "PAC", "state": "IN_PROGRESS"})
        self.assertFalse(order["can_claim"])

    def test_sim_without_a_line_offers_the_claim_process(self):
        order = self.client.get(STATUS).data["orders"][0]
        self.assertEqual(order["state"], "NETWORK_PROCESSING")
        self.assertTrue(order["can_claim"])
        self.assertEqual(Line.objects.count(), 0)                 # never linked automatically

    def test_other_accounts_orders_are_invisible(self):
        other = User.objects.create_user("other", "other@example.com", "pw")
        theirs = make_payment(email="other@example.com", user=other)
        response = self.client.get(STATUS, {"order_ref": theirs.order_ref})
        self.assertEqual(response.data["orders"], [])

    def test_line_on_another_account_says_nothing_about_it(self):
        other = User.objects.create_user("other", "other@example.com", "pw")
        Line.objects.create(owner=other, sim=self.sim, status=Line.Status.ACTIVE, current_msisdn=MSISDN)
        sim = self.client.get(STATUS).data["orders"][0]["sims"][0]
        self.assertEqual(sim["state"], "CANNOT_CONFIRM")
        self.assertNotIn("number_masked", sim)

    # ── Only real SIM orders are listed (15 Dec: abandoned checkouts showed) ──

    def _abandoned(self, minutes_old=31, **extra):
        payment = make_payment(user=self.user, status=CheckoutPayment.STATUS_PENDING,
                               sim_status=CheckoutPayment.SIM_NONE, **extra)
        CheckoutPayment.objects.filter(pk=payment.pk).update(
            created_at=timezone.now() - timedelta(minutes=minutes_old))
        return payment

    def test_payment_still_being_confirmed_shows_as_in_progress(self):
        CheckoutPayment.objects.filter(pk=self.payment.pk).update(status=CheckoutPayment.STATUS_PENDING)
        order = self.client.get(STATUS).data["orders"][0]
        self.assertEqual((order["state"], order["next_action"], order["sims"]),
                         ("PAYMENT_IN_PROGRESS", "WAIT", []))

    def test_abandoned_checkout_is_not_listed(self):
        abandoned = self._abandoned()
        refs = [o["order_ref"] for o in self.client.get(STATUS).data["orders"]]
        self.assertEqual(refs, [self.payment.order_ref])
        self.assertNotIn(abandoned.order_ref, refs)

    @override_settings(ACTIVATION_PENDING_VISIBLE_MINUTES=60)
    def test_pending_window_is_a_setting(self):
        self._abandoned(minutes_old=45)
        states = [o["state"] for o in self.client.get(STATUS).data["orders"]]
        self.assertIn("PAYMENT_IN_PROGRESS", states)

    def test_asking_for_an_abandoned_checkout_by_reference_returns_nothing(self):
        abandoned = self._abandoned()
        response = self.client.get(STATUS, {"order_ref": abandoned.order_ref})
        self.assertEqual(response.data["orders"], [])

    def test_order_without_a_sim_is_not_listed(self):
        accessory = CheckoutPayment.objects.create(
            email=EMAIL, user=self.user, amount_pence=999, status=CheckoutPayment.STATUS_PAID,
            payload={"cart": [{"type": "product", "title": "Case", "quantity": 1}]})
        refs = [o["order_ref"] for o in self.client.get(STATUS).data["orders"]]
        self.assertNotIn(accessory.order_ref, refs)

    def test_many_abandoned_checkouts_never_hide_a_real_order(self):
        for _ in range(35):
            self._abandoned()
        refs = [o["order_ref"] for o in self.client.get(STATUS).data["orders"]]
        self.assertEqual(refs, [self.payment.order_ref])

    def test_failed_payment_is_not_listed(self):
        CheckoutPayment.objects.filter(pk=self.payment.pk).update(status=CheckoutPayment.STATUS_FAILED)
        self.assertEqual(self.client.get(STATUS).data["orders"], [])

    def test_account_with_only_abandoned_checkouts_gets_an_empty_list(self):
        CheckoutPayment.objects.filter(pk=self.payment.pk).delete()
        self._abandoned()
        self._abandoned(minutes_old=600)
        response = self.client.get(STATUS)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["orders"], [])

    @override_settings(ACTIVATION_ESIM_SECURE_SETUP_ENABLED=True)
    def test_esim_points_to_secure_setup_and_never_shows_credentials(self):
        """A11."""
        payment = make_payment(user=self.user, sim_type="esim")
        sim = make_sim(payment, ICCID_2, esim=True)
        Line.objects.create(owner=self.user, sim=sim, status=Line.Status.ACTIVE, current_msisdn=MSISDN)
        response = self.client.get(STATUS, {"order_ref": payment.order_ref})
        order = response.data["orders"][0]
        self.assertEqual((order["state"], order["next_action"]), ("ESIM_SETUP_IN_MYZOIKO", "SET_UP_ESIM_IN_MYZOIKO"))
        self.assertNotIn("LPA", str(response.data))
        self.assertNotIn("SECRET", str(response.data))

    def test_esim_without_r2_is_just_active(self):
        payment = make_payment(user=self.user, sim_type="esim")
        sim = make_sim(payment, ICCID_2, esim=True)
        Line.objects.create(owner=self.user, sim=sim, status=Line.Status.ACTIVE, current_msisdn=MSISDN)
        order = self.client.get(STATUS, {"order_ref": payment.order_ref}).data["orders"][0]
        self.assertEqual(order["state"], "SIM_ACTIVE")

    @override_settings(ACTIVATION_CANARY_USER_IDS="999999")
    def test_canary_excludes_other_accounts(self):
        self.assertCode(self.client.get(STATUS), 404, "FEATURE_DISABLED")


# ── SIM match ────────────────────────────────────────────────────────────────


class SimMatchTests(Base):
    def test_match_and_no_match(self):
        """A06."""
        self.guest_pass()
        hit = self.client.post(MATCH, {"iccid": ICCID[:4] + " " + ICCID[4:]}, format="json")
        self.assertEqual(hit.data, {"matched": True, "sim_type": "psim"})
        miss = self.client.post(MATCH, {"iccid": ICCID_2}, format="json")
        self.assertEqual(miss.data, {"matched": False})
        self.assertNotIn(ICCID, str(hit.data))

    def test_another_orders_sim_never_matches(self):
        other = make_payment(email="other@example.com")
        make_sim(other, ICCID_2)
        self.guest_pass()
        self.assertEqual(self.client.post(MATCH, {"iccid": ICCID_2}, format="json").data, {"matched": False})

    def test_wrong_tries_are_limited(self):
        self.guest_pass()
        for _ in range(5):
            self.client.post(MATCH, {"iccid": ICCID_2}, format="json")
        self.assertCode(self.client.post(MATCH, {"iccid": ICCID}, format="json"), 429, "SIM_MATCH_LIMIT")

    def test_iccid_only_in_a_post_body(self):
        self.guest_pass()
        self.assertEqual(self.client.get(MATCH, {"iccid": ICCID}).status_code, 405)

    def test_bad_format(self):
        self.guest_pass()
        response = self.client.post(MATCH, {"iccid": "12345"}, format="json")
        self.assertCode(response, 400, "VALIDATION_ERROR")
        self.assertIn("iccid", response.data["errors"])

    def test_untrusted_origin_refused(self):
        self.guest_pass()
        response = self.client.post(MATCH, {"iccid": ICCID}, format="json", HTTP_ORIGIN="https://evil.example")
        self.assertCode(response, 403, "ORIGIN_NOT_ALLOWED")
        self.assertEqual(OrderAccessGrant.objects.get().sim_match_attempts, 0)

    def test_needs_a_pass(self):
        self.assertCode(self.client.post(MATCH, {"iccid": ICCID}, format="json"), 401, "NOT_VERIFIED")


# ── Assistance ───────────────────────────────────────────────────────────────


class AssistanceTests(Base):
    def test_one_case_per_problem(self):
        """A09: asking again returns the same case; one team alert."""
        self.guest_pass()
        outbox_before = len(mail.outbox)
        # The team alert goes out after the transaction commits.
        with self.captureOnCommitCallbacks(execute=True):
            first = self.client.post(HELP, {"kind": "still_pending"}, format="json")
        with self.captureOnCommitCallbacks(execute=True):
            again = self.client.post(HELP, {"kind": "still_pending"}, format="json")
        self.assertEqual((first.status_code, again.status_code), (201, 200))
        self.assertEqual(first.data["reference"], again.data["reference"])
        self.assertEqual(ActivationAssistanceCase.objects.count(), 1)
        self.assertEqual(len(mail.outbox) - outbox_before, 1)
        alert = mail.outbox[-1]
        self.assertIn(first.data["reference"], alert.body)
        self.assertNotIn(EMAIL, alert.body)
        status_body = self.client.get(STATUS).data["orders"][0]
        self.assertEqual(status_body["help_case"]["reference"], first.data["reference"])
        case = ActivationAssistanceCase.objects.get()
        self.assertEqual(case.evidence["order_state"], "NETWORK_PROCESSING")

    def test_not_for_an_active_sim(self):
        user = User.objects.create_user("owner", EMAIL, "pw")
        Line.objects.create(owner=user, sim=self.sim, status=Line.Status.ACTIVE, activated_at=timezone.now())
        self.guest_pass()
        self.assertCode(self.client.post(HELP, {"kind": "still_pending"}, format="json"), 409, "HELP_NOT_NEEDED")

    def test_sim_not_matched_needs_a_failed_match_first(self):
        self.guest_pass()
        self.assertCode(self.client.post(HELP, {"kind": "sim_not_matched"}, format="json"), 409, "HELP_NOT_NEEDED")
        self.client.post(MATCH, {"iccid": ICCID_2}, format="json")
        self.assertEqual(self.client.post(HELP, {"kind": "sim_not_matched"}, format="json").status_code, 201)

    def test_never_activates_or_claims(self):
        self.guest_pass()
        with mock.patch("apps.sims.transatel.get_service") as service:
            self.client.post(HELP, {"kind": "something_else"}, format="json")
        service.assert_not_called()
        self.assertEqual(Line.objects.count(), 0)

    def test_unknown_kind(self):
        self.guest_pass()
        self.assertCode(self.client.post(HELP, {"kind": "activate_it"}, format="json"), 400, "VALIDATION_ERROR")


# ── Service-live notice ──────────────────────────────────────────────────────


@override_settings(ACTIVATION_EMAIL_MODE="inline")
class ServiceLiveNoticeTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("owner", EMAIL, "pw")
        payment = make_payment(user=self.user)
        self.line = Line.objects.create(owner=self.user, sim=make_sim(payment), status=Line.Status.ACTIVE,
                                        current_msisdn=MSISDN, activated_at=timezone.now())

    @override_settings(ACTIVATION_SERVICE_LIVE_NOTICE_ENABLED=True)
    def test_sent_once_masked(self):
        """A14."""
        PortRequest.objects.create(line=self.line, code_type="PAC", status=PortRequest.Status.PENDING)
        signals.send(signals.line_activated, sender=None, line=self.line)
        signals.send(signals.line_activated, sender=None, line=self.line)   # replay
        self.assertEqual(len(mail.outbox), 1)
        body = mail.outbox[0].body
        self.assertEqual(mail.outbox[0].to, [EMAIL])
        self.assertIn(MSISDN[-4:], body)
        self.assertNotIn(MSISDN, body)
        self.assertNotIn(ICCID, body)
        self.assertIn("isn't complete yet", body)                           # transfer not called complete
        self.assertEqual(ServiceLiveNotice.objects.get().status, ServiceLiveNotice.Status.SENT)

    def test_off_writes_nothing(self):
        signals.send(signals.line_activated, sender=None, line=self.line)
        self.assertFalse(ServiceLiveNotice.objects.exists())
        self.assertEqual(len(mail.outbox), 0)

    @override_settings(ACTIVATION_SERVICE_LIVE_NOTICE_ENABLED=True)
    def test_unfinished_send_is_flagged_not_resent(self):
        notice = ServiceLiveNotice.objects.create(line=self.line, status=ServiceLiveNotice.Status.SENDING,
                                                  claimed_at=timezone.now() - timedelta(hours=2))
        call_command("send_service_live_notices", stdout=io.StringIO())
        notice.refresh_from_db()
        self.assertEqual(notice.status, ServiceLiveNotice.Status.FAILED)
        self.assertEqual(len(mail.outbox), 0)

    @override_settings(ACTIVATION_SERVICE_LIVE_NOTICE_ENABLED=True)
    def test_failed_send_retries_later(self):
        with mock.patch("apps.activation.services.live_notice.EmailMultiAlternatives.send", side_effect=OSError):
            signals.send(signals.line_activated, sender=None, line=self.line)
        notice = ServiceLiveNotice.objects.get()
        self.assertEqual((notice.status, notice.attempts), (ServiceLiveNotice.Status.PENDING, 1))
        call_command("send_service_live_notices", stdout=io.StringIO())
        notice.refresh_from_db()
        self.assertEqual(notice.status, ServiceLiveNotice.Status.SENT)


# ── The July 2026 form endpoints ─────────────────────────────────────────────


class LegacyFormSwitchTests(TestCase):
    @override_settings(ACTIVATION_LEGACY_FORM_ENABLED=False)
    def test_gone_when_switched_off(self):
        client = APIClient()
        for url in ("/api/otp/request/", "/api/otp/verify/", "/api/activate/"):
            response = client.post(url, {}, format="json")
            self.assertEqual(response.status_code, 410, url)
            self.assertEqual(response.data["code"], "GONE")
