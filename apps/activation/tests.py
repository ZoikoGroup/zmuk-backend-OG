"""Activate your SIM, Phase A: security fixes and the shared error format."""

import io
import re
from contextlib import redirect_stdout
from datetime import timedelta
from unittest import mock

from django.core import mail
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from apps.activation.models import EmailOtp, SimActivation
from apps.activation.utils import OTP_MAX_ATTEMPTS, OTP_MAX_PER_EMAIL_PER_HOUR

REQUEST = "/api/otp/request/"
VERIFY = "/api/otp/verify/"
ACTIVATE = "/api/activate/"
EMAIL = "customer@example.com"
ICCID = "8944000000000000001"


def form(**overrides):
    data = {
        "username": "customer", "email": EMAIL, "otp": "123456", "simSerial": ICCID,
        "title": "Mr", "firstName": "Sam", "lastName": "Smith", "dob": "1990-01-01",
        "zoikoPackage": "From your order", "country": "United Kingdom",
        "postcode": "SW1A 1AA", "city": "London", "address": "1 High Street",
        "activationType": "new_sim", "orderNumber": "",
    }
    data.update(overrides)
    return data


class ActivationTestCase(TestCase):
    def setUp(self):
        cache.clear()  # throttle counters
        self.client = APIClient()

    def request_code(self, email=EMAIL):
        response = self.client.post(REQUEST, {"email": email}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        return re.search(r"code is: (\d{6})", mail.outbox[-1].body).group(1)

    def verified(self, email=EMAIL):
        code = self.request_code(email)
        response = self.client.post(VERIFY, {"email": email, "otp": code}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        return code

    def assertError(self, response, http_status, code):
        self.assertEqual(response.status_code, http_status, response.data)
        self.assertEqual(response.data["code"], code)
        self.assertTrue(response.data["message"])
        self.assertEqual(response.data["detail"], response.data["message"])


class OtpRequestTests(ActivationTestCase):
    def test_sends_code_and_stores_only_a_hash(self):
        code = self.request_code()
        otp = EmailOtp.objects.get()
        self.assertNotIn(code, otp.code_hash)
        self.assertEqual(mail.outbox[0].to, [EMAIL])

    def test_email_is_normalised(self):
        self.request_code("  Customer@Example.COM ")
        self.assertEqual(EmailOtp.objects.get().email, EMAIL)

    def test_cooldown(self):
        self.request_code()
        response = self.client.post(REQUEST, {"email": EMAIL}, format="json")
        self.assertError(response, 429, "RATE_LIMITED")

    def test_hourly_cap_per_email(self):
        for i in range(OTP_MAX_PER_EMAIL_PER_HOUR):
            EmailOtp.objects.create(email=EMAIL, code_hash="x", expires_at=timezone.now())
        EmailOtp.objects.update(created_at=timezone.now() - timedelta(minutes=5))
        response = self.client.post(REQUEST, {"email": EMAIL}, format="json")
        self.assertError(response, 429, "RATE_LIMITED")

    def test_invalid_email(self):
        response = self.client.post(REQUEST, {"email": "not-an-email"}, format="json")
        self.assertError(response, 400, "VALIDATION_ERROR")
        self.assertIn("email", response.data["errors"])

    @override_settings(DEBUG=False)
    def test_send_failure_leaks_nothing_and_leaves_no_code(self):
        out = io.StringIO()
        with mock.patch("apps.activation.utils.send_mail", side_effect=OSError("535 auth failed smtp.secret.host")), \
                redirect_stdout(out):
            response = self.client.post(REQUEST, {"email": EMAIL}, format="json")
        self.assertError(response, 502, "EMAIL_SEND_FAILED")
        self.assertNotIn("smtp", str(response.data).lower())
        self.assertNotIn("535", str(response.data))
        self.assertEqual(out.getvalue(), "")          # no code printed on production
        self.assertFalse(EmailOtp.objects.exists())   # nothing usable left, no cooldown

    @override_settings(DEBUG=True)
    def test_send_failure_prints_code_only_in_debug(self):
        out = io.StringIO()
        with mock.patch("apps.activation.utils.send_mail", side_effect=OSError("down")), redirect_stdout(out):
            response = self.client.post(REQUEST, {"email": EMAIL}, format="json")
        self.assertEqual(response.status_code, 200)
        self.assertRegex(out.getvalue(), r"Code: \d{6}")

    def test_ip_rate_limit(self):
        for i in range(10):
            self.client.post(REQUEST, {"email": f"user{i}@example.com"}, format="json")
        response = self.client.post(REQUEST, {"email": "another@example.com"}, format="json")
        self.assertError(response, 429, "RATE_LIMITED")
        self.assertIn("Retry-After", response)


class OtpVerifyTests(ActivationTestCase):
    def test_correct_code(self):
        code = self.request_code()
        response = self.client.post(VERIFY, {"email": EMAIL, "otp": code}, format="json")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.data["verified"])
        self.assertTrue(EmailOtp.objects.get().verified)

    def test_email_case_does_not_matter(self):
        code = self.request_code()
        response = self.client.post(VERIFY, {"email": "CUSTOMER@example.com", "otp": code}, format="json")
        self.assertEqual(response.status_code, 200)

    def test_wrong_code(self):
        code = self.request_code()
        wrong = "000000" if code != "000000" else "111111"
        response = self.client.post(VERIFY, {"email": EMAIL, "otp": wrong}, format="json")
        self.assertError(response, 400, "OTP_INVALID")

    def test_locked_after_max_attempts(self):
        code = self.request_code()
        wrong = "000000" if code != "000000" else "111111"
        for _ in range(OTP_MAX_ATTEMPTS - 1):
            self.assertError(self.client.post(VERIFY, {"email": EMAIL, "otp": wrong}, format="json"),
                             400, "OTP_INVALID")
        self.assertError(self.client.post(VERIFY, {"email": EMAIL, "otp": wrong}, format="json"),
                         400, "OTP_INVALID")
        # Even the right code is refused once locked.
        self.assertError(self.client.post(VERIFY, {"email": EMAIL, "otp": code}, format="json"),
                         400, "OTP_INVALID")
        self.assertFalse(EmailOtp.objects.get().verified)

    def test_expired(self):
        code = self.request_code()
        EmailOtp.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
        response = self.client.post(VERIFY, {"email": EMAIL, "otp": code}, format="json")
        self.assertError(response, 400, "OTP_INVALID")

    def test_never_requested(self):
        response = self.client.post(VERIFY, {"email": EMAIL, "otp": "123456"}, format="json")
        self.assertError(response, 400, "OTP_INVALID")

    def test_all_failures_look_the_same(self):
        """A04: wrong, expired, locked and never-requested replies are identical."""
        replies = []

        # Never requested.
        replies.append(self.client.post(VERIFY, {"email": "nobody@example.com", "otp": "123456"}, format="json"))

        # Wrong code.
        code = self.request_code()
        wrong = "000000" if code != "000000" else "111111"
        replies.append(self.client.post(VERIFY, {"email": EMAIL, "otp": wrong}, format="json"))

        # Locked.
        EmailOtp.objects.filter(email=EMAIL).update(attempts=OTP_MAX_ATTEMPTS)
        replies.append(self.client.post(VERIFY, {"email": EMAIL, "otp": code}, format="json"))

        # Expired.
        other = "second@example.com"
        other_code = self.request_code(other)
        EmailOtp.objects.filter(email=other).update(expires_at=timezone.now() - timedelta(seconds=1))
        replies.append(self.client.post(VERIFY, {"email": other, "otp": other_code}, format="json"))

        self.assertEqual({r.status_code for r in replies}, {400})
        self.assertEqual(len({str(r.data) for r in replies}), 1, [r.data for r in replies])

    def test_no_live_code_still_runs_a_hash_check(self):
        """Timing: an email with no code costs a hash check like one with a code."""
        with mock.patch("apps.activation.utils.check_password", return_value=False) as checked:
            self.client.post(VERIFY, {"email": "nobody@example.com", "otp": "123456"}, format="json")
        checked.assert_called_once()

    def test_bad_format(self):
        response = self.client.post(VERIFY, {"email": EMAIL, "otp": "12ab"}, format="json")
        self.assertError(response, 400, "VALIDATION_ERROR")
        self.assertIn("otp", response.data["errors"])


class ActivateTests(ActivationTestCase):
    def test_requires_verified_email(self):
        response = self.client.post(ACTIVATE, form(), format="json")
        self.assertError(response, 400, "VERIFICATION_REQUIRED")
        self.assertFalse(SimActivation.objects.exists())

    def test_saves_without_the_code(self):
        code = self.verified()
        response = self.client.post(ACTIVATE, form(otp=code), format="json")
        self.assertEqual(response.status_code, 201, response.data)
        row = SimActivation.objects.get()
        self.assertEqual(row.otp, "")
        self.assertNotIn("otp", response.data)

    def test_code_is_used_once(self):
        code = self.verified()
        self.assertEqual(self.client.post(ACTIVATE, form(otp=code), format="json").status_code, 201)
        response = self.client.post(ACTIVATE, form(otp=code), format="json")
        self.assertError(response, 400, "VERIFICATION_REQUIRED")

    def test_iccid_is_checked(self):
        self.verified()
        for bad in ("not-a-sim", "1234", "8944" + "0" * 30):
            response = self.client.post(ACTIVATE, form(simSerial=bad), format="json")
            self.assertError(response, 400, "VALIDATION_ERROR")
            self.assertIn("simSerial", response.data["errors"])
        self.assertFalse(SimActivation.objects.exists())

    def test_iccid_spaces_removed(self):
        code = self.verified()
        response = self.client.post(ACTIVATE, form(otp=code, simSerial="8944 0000 0000 0000 001"), format="json")
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(SimActivation.objects.get().sim_serial, ICCID)

    def test_invalid_form_does_not_use_up_the_code(self):
        code = self.verified()
        self.client.post(ACTIVATE, form(otp=code, simSerial="bad"), format="json")
        response = self.client.post(ACTIVATE, form(otp=code), format="json")
        self.assertEqual(response.status_code, 201, response.data)

    def test_under_18(self):
        self.verified()
        dob = (timezone.now().date() - timedelta(days=365 * 10)).isoformat()
        response = self.client.post(ACTIVATE, form(dob=dob), format="json")
        self.assertError(response, 400, "VALIDATION_ERROR")
        self.assertIn("dob", response.data["errors"])




class LegacyAdminTests(TestCase):
    """D10 / A15: historic form rows are frozen and only visible with a permission."""

    url = "/admin/activation/simactivation/"

    def setUp(self):
        from django.contrib.auth import get_user_model

        User = get_user_model()
        self.row = SimActivation.objects.create(
            username="u", email=EMAIL, otp="654321", sim_serial=ICCID, title="Mr", first_name="A",
            last_name="B", dob="1990-01-01", zoiko_package="p", country="UK", postcode="X", city="Y", address="Z",
        )
        self.staff = User.objects.create_user(username="staff", email="staff@example.com", password="pw-123456!",
                                              is_staff=True)
        self.dpo = User.objects.create_user(username="dpo", email="dpo@example.com", password="pw-123456!",
                                            is_staff=True)
        from django.contrib.auth.models import Permission

        self.dpo.user_permissions.add(Permission.objects.get(codename="view_legacy_activation"))
        # Even the default Django view/change/delete permissions must not open it up.
        self.staff.user_permissions.add(*Permission.objects.filter(
            codename__in=["view_simactivation", "change_simactivation", "delete_simactivation"]))

    def test_ordinary_staff_cannot_see_it(self):
        self.client.force_login(self.staff)
        self.assertEqual(self.client.get(self.url).status_code, 403)
        self.assertEqual(self.client.get(f"{self.url}{self.row.pk}/change/").status_code, 403)

    def test_permitted_staff_see_it_read_only_without_the_code(self):
        self.client.force_login(self.dpo)
        self.assertEqual(self.client.get(self.url).status_code, 200)
        page = self.client.get(f"{self.url}{self.row.pk}/change/")
        self.assertEqual(page.status_code, 200)
        self.assertNotContains(page, "654321")
        self.assertNotContains(page, 'name="email"')        # no editable inputs
        self.assertEqual(self.client.get(f"{self.url}add/").status_code, 403)
        self.assertEqual(self.client.get(f"{self.url}{self.row.pk}/delete/").status_code, 403)

    def test_nothing_can_be_changed_or_deleted(self):
        self.client.force_login(self.dpo)
        self.client.post(f"{self.url}{self.row.pk}/change/", {"email": "changed@example.com"})
        self.client.post(f"{self.url}{self.row.pk}/delete/", {"post": "yes"})
        self.row.refresh_from_db()
        self.assertEqual((self.row.email, self.row.otp), (EMAIL, "654321"))   # kept for the DPO

    def test_otp_codes_are_not_in_the_admin(self):
        from django.contrib import admin

        from apps.activation.models import EmailOtp as Otp

        self.assertNotIn(Otp, admin.site._registry)
