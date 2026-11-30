"""R1 containment evidence (CTO Directive 28 Nov 2026): U1, U2, U3 and adjacent exposure.

Each test is a negative check Security asked for: anonymous, guessed-reference,
cross-account and logged-out attempts get nothing; no ordinary response, log,
console line or non-privileged admin page carries an installable eSIM
credential or a full SIM identifier; QR images are not publicly reachable.
"""

import base64
import contextlib
import io
import json
import shutil
import tempfile
from pathlib import Path
from unittest import mock

from django.contrib.auth.models import Permission, User
from django.core.management import CommandError, call_command
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient

from apps.sims import emails, esim
from apps.sims.media import is_protected_media
from apps.sims.models import Order, Sim

LPA = "LPA:1$smdp.example$SECRET-MATCH-42"
ICCID = "89443042333290962940"
IMSI = "234336570212778"
MSISDN = "+447940832641"
PNG_1PX = base64.b64encode(
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89"
    b"\x00\x00\x00\rIDATx\x9cc\xf8\x0f\x00\x00\x01\x01\x00\x05\x18\xd8N\x00\x00\x00\x00IEND\xaeB`\x82"
).decode()


def token_client(user):
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Token {Token.objects.create(user=user).key}")
    return client


class R1Base(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user("owner", "owner@example.com", "x-Strong-pass-1")
        self.other = User.objects.create_user("other", "other@example.com", "x-Strong-pass-1")
        self.sim = Sim.objects.create(
            iccid=ICCID, imsi=IMSI, msisdn=MSISDN, type_of_sim="eUICC", provisioning_status="Active",
            inventory=Sim.Inventory.ACTIVATED, order_reference="ZK-77", esim_qr_value=LPA,
            esim_activation_code=LPA, esim_smdp_address="smdp.example", esim_qr_status="RELEASED",
            esim_qr_data_url=f"data:image/png;base64,{PNG_1PX}",
        )
        self.order = Order.objects.create(
            order_reference="ZK-77", email="owner@example.com", status=Order.STATUS_COMPLETED,
            assigned=[{"iccid": ICCID, "msisdn": MSISDN, "sim_type": "esim", "transaction_id": "tx-9"}],
            errors=["transatel internals"],
        )

    def assert_no_secrets(self, payload):
        text = json.dumps(payload, default=str)
        for secret in (LPA, "SECRET-MATCH-42", ICCID, IMSI, MSISDN, "transatel internals", "base64,"):
            self.assertNotIn(secret, text)


class U1U2OrderApiTests(R1Base):
    def test_anonymous_requests_are_denied(self):
        anon = APIClient()
        self.assertEqual(anon.post("/api/v1/sims/orders/by-user/", {"email": "owner@example.com"},
                                   format="json").status_code, 401)
        self.assertEqual(anon.get("/api/v1/sims/orders/ZK-77/").status_code, 401)
        self.assertEqual(anon.get("/api/v1/sims/my-orders/").status_code, 401)

    def test_email_in_body_never_selects_someone_elses_orders(self):
        response = token_client(self.other).post("/api/v1/sims/orders/by-user/",
                                                 {"email": "owner@example.com"}, format="json")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["orders"], [])

    def test_guessed_reference_of_another_account_is_404(self):
        response = token_client(self.other).get("/api/v1/sims/orders/ZK-77/")
        self.assertEqual(response.status_code, 404)
        self.assert_no_secrets(response.data)

    def test_owner_sees_order_without_credentials(self):
        response = token_client(self.owner).get("/api/v1/sims/orders/ZK-77/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Cache-Control"], "no-store")
        order = response.data["order"]
        self.assertNotIn("assigned", order)
        self.assertNotIn("errors", order)
        line = order["sims"][0]
        self.assertTrue(line["esim_ready"])
        self.assertEqual((line["esim_qr_value"], line["esim_activation_code"]), ("", ""))
        self.assertIsNone(line["esim_qr_image_url"])
        self.assertEqual((line["iccid"], line["msisdn"]), ("…2940", "•••• ••2641"))
        self.assert_no_secrets(response.data)

    def test_by_user_returns_own_orders_redacted(self):
        response = token_client(self.owner).post("/api/v1/sims/orders/by-user/", {}, format="json")
        self.assertEqual([o["order_reference"] for o in response.data["orders"]], ["ZK-77"])
        self.assert_no_secrets(response.data)

    def test_order_linked_by_account_id_is_owned(self):
        Order.objects.create(order_reference="ZK-ID", email="different@example.com", user_id=str(self.other.pk))
        response = token_client(self.other).get("/api/v1/sims/orders/ZK-ID/")
        self.assertEqual(response.status_code, 200)

    def test_my_orders_carries_no_secrets(self):
        response = token_client(self.owner).get("/api/v1/sims/my-orders/")
        self.assertEqual(response.status_code, 200)
        self.assert_no_secrets(response.data)

    def test_logged_out_token_is_refused(self):
        client = token_client(self.owner)
        Token.objects.filter(user=self.owner).delete()
        self.assertEqual(client.get("/api/v1/sims/orders/ZK-77/").status_code, 401)


class U3MediaTests(TestCase):
    def setUp(self):
        self.media = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.media, ignore_errors=True)
        (self.media / "esim_qr" / "2026" / "04").mkdir(parents=True)
        (self.media / "esim_qr" / "2026" / "04" / f"{ICCID}.png").write_bytes(b"png")
        (self.media / "blog").mkdir()
        (self.media / "blog" / "photo.txt").write_text("public")

    def test_protected_path_detection(self):
        for path in ("esim_qr/2026/04/x.png", "ESIM_QR/2026/04/x.png", "blog/../esim_qr/x.png",
                     "/esim_qr/x.png", "esim_qr", "esim_qr%2Fx.png", "esim_qr\\x.png"):
            self.assertTrue(is_protected_media(path), path)
        for path in ("blog/photo.txt", "esim_qr_other/x.png", "switch/doc.pdf"):
            self.assertFalse(is_protected_media(path), path)

    def test_qr_files_not_served_to_anyone(self):
        staff = User.objects.create_user("st", "st@example.com", "x-Strong-pass-1", is_staff=True)
        with override_settings(MEDIA_ROOT=str(self.media)):
            anon, logged_in = Client(), Client()
            logged_in.force_login(staff)
            for client in (anon, logged_in):
                self.assertEqual(client.get(f"/media/esim_qr/2026/04/{ICCID}.png").status_code, 404)
                self.assertEqual(client.get(f"/media/ESIM_QR/2026/04/{ICCID}.png").status_code, 404)
            self.assertEqual(anon.get("/media/blog/photo.txt").status_code, 200)


class NoNewQrFilesTests(R1Base):
    def test_delivery_no_longer_writes_a_qr_file(self):
        Sim.objects.filter(pk=self.sim.pk).update(esim_qr_value="", esim_qr_emailed=False)
        self.sim.refresh_from_db()
        service = mock.Mock(get_esim_qr=mock.Mock(return_value={
            "qr_code_value": LPA, "qr_code_data_url": f"data:image/png;base64,{PNG_1PX}", "activation_code": LPA,
        }))
        with mock.patch("apps.sims.esim.customer_for", return_value=("buyer@example.com", "B")), \
                mock.patch("apps.sims.esim.send_esim_qr_email", return_value=True):
            self.assertEqual(esim.deliver_qr(service, self.sim), "sent")
        self.sim.refresh_from_db()
        self.assertFalse(self.sim.esim_qr_image)

    def test_backfill_command_is_disabled(self):
        with self.assertRaises(CommandError):
            call_command("backfill_esim_qr_image")


class LogHygieneTests(R1Base):
    def _send(self, fn, fail=False):
        out = io.StringIO()
        patch = mock.patch("apps.sims.emails.EmailMultiAlternatives.send",
                           side_effect=RuntimeError("smtp") if fail else None)
        with patch, contextlib.redirect_stdout(out), self.assertLogs("apps.sims", level="INFO") as logs:
            fn("buyer@example.com", "Buyer", self.sim, "ZK-77")
        return out.getvalue(), "\n".join(logs.output)

    def test_no_recipient_identifiers_or_secrets_in_logs_or_console(self):
        for fn in (emails.send_esim_qr_email, emails.send_psim_details_email):
            for fail in (False, True):
                stdout, logs = self._send(fn, fail)
                self.assertEqual(stdout, "", f"{fn.__name__} printed to the console")
                for secret in ("buyer@example.com", ICCID, IMSI, MSISDN, LPA):
                    self.assertNotIn(secret, logs)
                self.assertIn("…2940", logs)


class AdminCredentialTests(R1Base):
    def setUp(self):
        super().setUp()
        self.plain_staff = User.objects.create_user("ops", "ops@zoiko.test", "x-Strong-pass-1", is_staff=True)
        self.plain_staff.user_permissions.add(*Permission.objects.filter(
            content_type__app_label="sims", codename__in=["view_sim", "change_sim", "view_order"]))
        self.privileged = User.objects.create_user("sec", "sec@zoiko.test", "x-Strong-pass-1", is_staff=True)
        self.privileged.user_permissions.add(*Permission.objects.filter(
            content_type__app_label="sims",
            codename__in=["view_sim", "change_sim", "view_order", "view_esim_credentials"]))

    def page(self, user, url):
        client = Client()
        client.force_login(user)
        return client.get(url)

    def test_staff_without_permission_see_no_credentials(self):
        sim_page = self.page(self.plain_staff, reverse("admin:sims_sim_change", args=[self.sim.pk]))
        self.assertEqual(sim_page.status_code, 200)
        self.assertNotContains(sim_page, "SECRET-MATCH-42")
        self.assertNotContains(sim_page, "sims/sim/%d/esim-qr/" % self.sim.pk)
        order_page = self.page(self.plain_staff, reverse("admin:sims_order_change", args=[self.order.pk]))
        self.assertNotContains(order_page, "esim-qr")
        self.assertEqual(self.page(self.plain_staff, reverse("admin:sims_sim_esim_qr", args=[self.sim.pk])).status_code, 403)

    def test_privileged_staff_see_credentials_via_authenticated_view(self):
        sim_page = self.page(self.privileged, reverse("admin:sims_sim_change", args=[self.sim.pk]))
        self.assertContains(sim_page, "SECRET-MATCH-42")
        self.assertContains(sim_page, reverse("admin:sims_sim_esim_qr", args=[self.sim.pk]))
        self.assertNotContains(sim_page, "/media/esim_qr/")
        image = self.page(self.privileged, reverse("admin:sims_sim_esim_qr", args=[self.sim.pk]))
        self.assertEqual((image.status_code, image["Content-Type"]), (200, "image/png"))
        self.assertIn("no-store", image["Cache-Control"])

    def test_credentials_are_read_only_even_for_privileged_staff(self):
        sim_page = self.page(self.privileged, reverse("admin:sims_sim_change", args=[self.sim.pk]))
        self.assertNotContains(sim_page, 'name="esim_activation_code"')
