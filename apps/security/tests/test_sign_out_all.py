"""Sign out of all devices (CT-004 CTO V1.2 §7) and the step 0 audit command."""

import io

from django.contrib.auth.models import Permission, User
from django.contrib.auth.tokens import default_token_generator
from django.core import mail
from django.core.management import call_command
from django.test import TestCase
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient

from apps.security.models import SessionRevocation
from apps.support.models import SupportTicket

Source = SessionRevocation.Source
DASHBOARD = "/api/accounts/dashboard/"
SIGN_OUT_ALL = "/api/accounts/sign-out-all/"


def client_for(token):
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Token {token.key}")
    return client


class SignOutAllTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("alice", "alice@example.com", "Old-password-1!")
        self.token = Token.objects.create(user=self.user)
        self.other = User.objects.create_user("bob", "bob@example.com", "Bob-password-1!")
        self.other_token = Token.objects.create(user=self.other)

    def test_needs_sign_in(self):
        self.assertEqual(APIClient().post(SIGN_OUT_ALL, {"confirm": True}, format="json").status_code, 401)

    def test_needs_explicit_confirmation(self):
        for body in ({}, {"confirm": "true"}, {"confirm": 1}):
            res = client_for(self.token).post(SIGN_OUT_ALL, body, format="json")
            self.assertEqual(res.status_code, 400)
            self.assertEqual(res.json()["code"], "CONFIRMATION_REQUIRED")
        self.assertTrue(Token.objects.filter(user=self.user).exists())
        self.assertFalse(SessionRevocation.objects.exists())

    def test_signs_out_every_device_immediately(self):
        stolen_copy = client_for(self.token)  # same token on another device
        self.assertEqual(stolen_copy.get(DASHBOARD).status_code, 200)

        with self.captureOnCommitCallbacks(execute=True):
            res = client_for(self.token).post(SIGN_OUT_ALL, {"confirm": True}, format="json",
                                              HTTP_USER_AGENT="TestBrowser/1.0", REMOTE_ADDR="203.0.113.7")
        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.json()["signed_out"])

        self.assertEqual(stolen_copy.get(DASHBOARD).status_code, 401)
        self.assertFalse(Token.objects.filter(user=self.user).exists())
        # Other customers are untouched.
        self.assertEqual(client_for(self.other_token).get(DASHBOARD).status_code, 200)

        record = SessionRevocation.objects.get()
        self.assertEqual((record.user, record.source, record.actor), (self.user, Source.CUSTOMER, self.user))
        self.assertEqual(record.tokens_revoked, 1)
        self.assertEqual(record.ip_address, "203.0.113.7")
        self.assertEqual(record.user_agent, "TestBrowser/1.0")
        self.assertTrue(record.customer_notified)

        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["alice@example.com"])
        self.assertIn("signed out", mail.outbox[0].subject)
        self.assertIn("contact-us", mail.outbox[0].body)

    def test_new_sign_in_works_afterwards(self):
        client_for(self.token).post(SIGN_OUT_ALL, {"confirm": True}, format="json")
        res = APIClient().post("/api/accounts/login/", {"email": "alice@example.com",
                                                        "password": "Old-password-1!"}, format="json")
        self.assertEqual(res.status_code, 200)
        new_key = res.json()["token"]
        self.assertNotEqual(new_key, self.token.key)
        self.assertEqual(client_for(Token.objects.get(key=new_key)).get(DASHBOARD).status_code, 200)

    def test_bad_forwarded_ip_is_not_stored(self):
        client_for(self.token).post(SIGN_OUT_ALL, {"confirm": True}, format="json",
                                    HTTP_X_FORWARDED_FOR="not-an-ip, 10.0.0.1")
        self.assertIsNone(SessionRevocation.objects.get().ip_address)

    def test_email_failure_does_not_undo_sign_out(self):
        self.user.email = ""
        self.user.save()
        with self.captureOnCommitCallbacks(execute=True):
            res = client_for(self.token).post(SIGN_OUT_ALL, {"confirm": True}, format="json")
        self.assertEqual(res.status_code, 200)
        self.assertFalse(Token.objects.filter(user=self.user).exists())
        self.assertFalse(SessionRevocation.objects.get().customer_notified)
        self.assertEqual(len(mail.outbox), 0)


class PasswordResetSignsOutTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("alice", "alice@example.com", "Old-password-1!")
        self.token = Token.objects.create(user=self.user)

    def reset_url(self):
        uid = urlsafe_base64_encode(force_bytes(self.user.pk))
        return f"/api/accounts/reset-password/{uid}/{default_token_generator.make_token(self.user)}/"

    def test_reset_signs_out_existing_sessions(self):
        thief = client_for(self.token)
        with self.captureOnCommitCallbacks(execute=True):
            res = APIClient().post(self.reset_url(), {"password": "New-password-2!", "password2": "New-password-2!"},
                                   format="json")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(thief.get(DASHBOARD).status_code, 401)
        record = SessionRevocation.objects.get()
        self.assertEqual(record.source, Source.PASSWORD_RESET)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("password was reset", mail.outbox[0].body)

    def test_failed_reset_signs_nobody_out(self):
        res = APIClient().post(self.reset_url(), {"password": "New-password-2!", "password2": "different-3!"},
                               format="json")
        self.assertEqual(res.status_code, 400)
        self.assertTrue(Token.objects.filter(user=self.user).exists())
        self.assertFalse(SessionRevocation.objects.exists())


class SecurityStaffSignOutTests(TestCase):
    ADD_URL = "/admin/security/sessionrevocation/add/"

    def setUp(self):
        self.customer = User.objects.create_user("alice", "alice@example.com", "Old-password-1!")
        self.token = Token.objects.create(user=self.customer)
        self.agent = User.objects.create_user("agent", "agent@zoiko.test", "Agent-password-1!", is_staff=True)

    def grant(self, *codenames):
        self.agent.user_permissions.add(*Permission.objects.filter(
            content_type__app_label="security", codename__in=codenames))

    def test_staff_without_permission_cannot_sign_out(self):
        self.client.force_login(self.agent)
        res = self.client.post(self.ADD_URL, {"user": self.customer.pk, "reason": "suspected compromise"})
        self.assertEqual(res.status_code, 403)
        self.assertTrue(Token.objects.filter(user=self.customer).exists())

    def test_reason_is_required(self):
        self.grant("add_sessionrevocation", "view_sessionrevocation")
        self.client.force_login(self.agent)
        res = self.client.post(self.ADD_URL, {"user": self.customer.pk, "reason": ""})
        self.assertEqual(res.status_code, 200)  # form shown again with an error
        self.assertTrue(Token.objects.filter(user=self.customer).exists())
        self.assertFalse(SessionRevocation.objects.exists())

    def test_security_agent_signs_customer_out(self):
        self.grant("add_sessionrevocation", "view_sessionrevocation")
        self.client.force_login(self.agent)
        with self.captureOnCommitCallbacks(execute=True):
            res = self.client.post(self.ADD_URL, {"user": self.customer.pk, "reason": "Incident SEC-42"})
        self.assertEqual(res.status_code, 302)
        self.assertEqual(client_for(self.token).get(DASHBOARD).status_code, 401)
        record = SessionRevocation.objects.get()
        self.assertEqual((record.source, record.actor, record.reason), (Source.SECURITY_STAFF, self.agent,
                                                                       "Incident SEC-42"))
        self.assertEqual(record.tokens_revoked, 1)
        self.assertIn("security team", mail.outbox[0].body)

    def test_records_cannot_be_changed_or_deleted(self):
        self.grant("add_sessionrevocation", "view_sessionrevocation", "change_sessionrevocation",
                   "delete_sessionrevocation")
        self.client.force_login(self.agent)
        self.client.post(self.ADD_URL, {"user": self.customer.pk, "reason": "Incident SEC-42"})
        record = SessionRevocation.objects.get()
        base = f"/admin/security/sessionrevocation/{record.pk}"
        self.client.post(f"{base}/change/", {"user": self.agent.pk, "reason": "edited"})
        self.assertEqual(self.client.post(f"{base}/delete/", {"post": "yes"}).status_code, 403)
        record.refresh_from_db()
        self.assertEqual((record.user, record.reason), (self.customer, "Incident SEC-42"))


class SimulatedReportAuditCommandTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("alice", "alice@example.com", "pw-Alice-123!")

    def ticket(self, category, subject):
        return SupportTicket.objects.create(user=self.user, category=category, subject=subject, message="m")

    def run_command(self, *args):
        out = io.StringIO()
        call_command("find_simulated_sim_reports", *args, stdout=out)
        return out.getvalue()

    def test_finds_fake_flow_tickets_only(self):
        self.ticket("security", "URGENT: Stolen/Lost SIM Report - Line abc")
        self.ticket("sim_replacement", "SIM Replacement Requested: Line abc (damaged)")
        self.ticket("billing", "Question about my bill")
        out = self.run_command()
        self.assertIn("Tickets found: 2 (lost/stolen: 1, replacement: 1); customers: 1", out)
        self.assertNotIn("alice@example.com", out)
        self.assertIn("does NOT prove", out)

    def test_contact_only_when_asked(self):
        self.ticket("security", "URGENT: Stolen/Lost SIM Report - Line abc")
        self.assertIn("alice@example.com", self.run_command("--include-contact"))

    def test_empty_result_still_warns(self):
        out = self.run_command()
        self.assertIn("Tickets found: 0", out)
        self.assertIn("access logs", out)
