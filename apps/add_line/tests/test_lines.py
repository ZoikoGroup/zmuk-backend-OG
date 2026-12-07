from decimal import Decimal

from django.contrib.auth.models import User
from django.core import mail
from django.core.cache import cache
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from apps.add_line.models import (
    AddLineOrder, CapacityHold, Line, LineCapOverride, LineClaim, LineEvent, PortRequest,
)
from apps.add_line.services import capacity, claims
from apps.plans.models import Plan
from apps.sims.models import Order as SimOrder
from apps.sims.models import Sim

ICCID = "8944000000000000001"


@override_settings(MAX_CONSUMER_LINES=5, ADD_LINE_CLAIM_AUTO_APPROVE=True)
class ClaimTests(TestCase):
    def setUp(self):
        cache.clear()  # claim throttle
        self.user = User.objects.create_user("alice", "alice@example.com", "pw")
        self.plan = Plan.objects.create(name="Max 30GB", price=Decimal("15"), duration_days=30,
                                        transatelID="TSL_UK_30GB")
        self.order = SimOrder.objects.create(
            order_reference="ZK-100", email="other@example.com", billing_email="Alice@Example.com",
            payload={"items": [{"transatelID": "TSL_UK_30GB", "simType": "esim", "quantity": 1}]},
        )
        self.sim = Sim.objects.create(iccid=ICCID, msisdn="447700900001", order_reference="ZK-100",
                                      inventory=Sim.Inventory.ACTIVATED, provisioning_status="Active")
        self.client = APIClient()
        self.client.force_authenticate(self.user)

    def claim(self, **data):
        return self.client.post("/api/v1/lines/claims/", data, format="json")

    def test_strong_evidence_auto_links(self):
        resp = self.claim(iccid=ICCID, order_reference="ZK-100")
        self.assertEqual(resp.status_code, 201)
        self.assertEqual(resp.json()["status"], "approved")
        line = Line.objects.get()
        self.assertEqual((line.owner, line.sim, line.source, line.status, line.plan),
                         (self.user, self.sim, Line.Source.LEGACY_CLAIM, Line.Status.ACTIVE, self.plan))
        self.assertEqual(resp.json()["line_id"], str(line.uuid))

    def test_email_alone_never_links(self):
        """Matching email but no ICCID (no proof of possession) → queued."""
        resp = self.claim(msisdn="07700900001", order_reference="ZK-100")
        self.assertEqual(resp.json()["status"], "submitted")
        self.assertFalse(Line.objects.exists())

    def test_different_account_email_queued(self):
        self.client.force_authenticate(User.objects.create_user("bob", "bob@example.com", "pw"))
        self.assertEqual(self.claim(iccid=ICCID, order_reference="ZK-100").json()["status"], "submitted")
        self.assertFalse(Line.objects.exists())

    def test_mismatched_number_queued(self):
        resp = self.claim(iccid=ICCID, order_reference="ZK-100", msisdn="07700900999")
        self.assertEqual(resp.json()["status"], "submitted")

    def test_already_linked_sim_queued(self):
        Line.objects.create(owner=User.objects.create_user("bob", "b@example.com", "pw"), sim=self.sim,
                            status=Line.Status.ACTIVE)
        self.assertEqual(self.claim(iccid=ICCID, order_reference="ZK-100").json()["status"], "submitted")

    def test_no_match_looks_the_same_as_queued(self):
        miss = self.claim(iccid="8944999999999999999", order_reference="ZK-NOPE").json()
        queued = self.claim(msisdn="07700900001", order_reference="ZK-100").json()
        self.assertEqual({k: miss[k] for k in ("status", "message")},
                         {k: queued[k] for k in ("status", "message")})
        self.assertNotIn("evidence", miss)

    @override_settings(ADD_LINE_CLAIM_AUTO_APPROVE=False)
    def test_auto_approve_can_be_switched_off(self):
        self.assertEqual(self.claim(iccid=ICCID, order_reference="ZK-100").json()["status"], "submitted")

    def test_needs_two_identifiers(self):
        resp = self.claim(iccid=ICCID)
        self.assertEqual((resp.status_code, resp.json()["code"]), (400, "MORE_DETAILS_NEEDED"))

    def test_open_claims_capped(self):
        for i in range(claims.MAX_OPEN_CLAIMS):
            self.claim(msisdn="07700900001", order_reference=f"ZK-{i}")
        self.assertEqual(self.claim(msisdn="07700900001", order_reference="ZK-X").status_code, 429)

    def test_support_approve_and_reject(self):
        support = User.objects.create_user("support", "s@example.com", "pw", is_staff=True)
        claim = LineClaim.objects.get(pk=self.claim(msisdn="07700900001", order_reference="ZK-100").json()["id"])
        line = claims.approve(claim, reviewer=support, note="checked ID on phone")
        claim.refresh_from_db()
        self.assertEqual((claim.status, claim.reviewed_by, claim.resulting_line), ("approved", support, line))
        with self.assertRaises(claims.ClaimError):
            claims.approve(claim, reviewer=support)

        other = LineClaim.objects.create(owner=self.user, iccid="1")
        self.assertTrue(claims.reject(other, reviewer=support, note="no proof"))
        self.assertFalse(claims.reject(other, reviewer=support))

    def test_approve_refuses_sim_on_live_line(self):
        claim = LineClaim.objects.create(owner=self.user, matched_sim=self.sim)
        Line.objects.create(owner=self.user, sim=self.sim, status=Line.Status.ACTIVE)
        with self.assertRaises(claims.ClaimError) as ctx:
            claims.approve(claim, reviewer=None)
        self.assertEqual(ctx.exception.code, "SIM_ALREADY_LINKED")


@override_settings(MAX_CONSUMER_LINES=5, ADD_LINE_CLAIM_AUTO_APPROVE=True)
class ClaimLineLimitTests(TestCase):
    """Five-line addendum 03: a claim at the limit waits for assisted review."""

    setUp = ClaimTests.setUp
    claim = ClaimTests.claim

    def fill(self, n=5):
        for _ in range(n):
            Line.objects.create(owner=self.user, status=Line.Status.ACTIVE)

    def test_strong_claim_at_the_limit_is_held_not_approved(self):
        self.fill()
        resp = self.claim(iccid=ICCID, order_reference="ZK-100")
        self.assertEqual(resp.status_code, 201)
        self.assertEqual(resp.json()["status"], "submitted")  # same answer as any queued claim
        claim = LineClaim.objects.get()
        self.assertTrue(claim.evidence["at_line_limit"])
        self.assertEqual(Line.objects.filter(owner=self.user).count(), 5)  # nothing added or removed
        event = LineEvent.objects.get(kind="line_limit_refused")
        self.assertEqual((event.detail["route"], event.detail["claim_id"]), ("claim", claim.pk))

    def test_support_cannot_approve_at_the_limit_without_an_exception(self):
        self.fill()
        claim = LineClaim.objects.create(owner=self.user, matched_sim=self.sim)
        with self.assertRaises(claims.ClaimError) as ctx:
            claims.approve(claim, reviewer=None)
        self.assertEqual((ctx.exception.code, ctx.exception.status), ("LINE_LIMIT_REACHED", 409))
        claim.refresh_from_db()
        self.assertEqual(claim.status, LineClaim.Status.SUBMITTED)

    def test_approved_exception_lets_support_approve(self):
        self.fill()
        LineCapOverride.objects.create(owner=self.user, max_lines=6, reason="agreed with customer")
        claim = LineClaim.objects.create(owner=self.user, matched_sim=self.sim)
        claims.approve(claim, reviewer=None)
        self.assertEqual(Line.objects.filter(owner=self.user).count(), 6)

    def test_website_sim_uses_its_own_paid_slot(self):
        """A SIM this account bought on the website is already counted: no double count."""
        self.fill(4)
        capacity.reserve_for_checkout(self.user, 1, "ZK-100")
        capacity.mark_checkout_paid("ZK-100")  # 4 lines + 1 paid slot = full
        resp = self.claim(iccid=ICCID, order_reference="ZK-100")
        self.assertEqual(resp.json()["status"], "approved")
        usage = capacity.get_usage(self.user)
        self.assertEqual((usage.lines, usage.holds, usage.used), (5, 0, 5))
        hold = CapacityHold.objects.get(checkout_reference="ZK-100")
        self.assertEqual((hold.status, hold.consumed_by), (CapacityHold.Status.CONSUMED, Line.objects.get(sim=self.sim)))

    def test_another_accounts_order_slot_is_not_used(self):
        other = User.objects.create_user("carol", "carol@example.com", "pw")
        capacity.reserve_for_checkout(other, 1, "ZK-100")
        self.fill()
        claim = LineClaim.objects.create(owner=self.user, matched_sim=self.sim)
        with self.assertRaises(claims.ClaimError):
            claims.approve(claim, reviewer=None)


@override_settings(MAX_CONSUMER_LINES=5)
class OverLimitAccountTests(TestCase):
    """Addendum 01: accounts already above five are flagged once, never suspended."""

    def setUp(self):
        self.user = User.objects.create_user("alice", "alice@example.com", "pw")
        self.other = User.objects.create_user("bob", "bob@example.com", "pw")

    def give(self, user, n, status=Line.Status.ACTIVE):
        for _ in range(n):
            Line.objects.create(owner=user, status=status)

    def alerts(self):
        return [m for m in mail.outbox if "above the line limit" in m.subject]

    def test_over_limit_account_is_flagged_once_without_pii(self):
        self.give(self.user, 7)
        self.give(self.other, 5)  # at the limit, not over
        self.assertEqual(capacity.flag_over_limit_accounts(), 1)
        self.assertEqual(capacity.flag_over_limit_accounts(), 0)  # no repeat
        alerts = self.alerts()
        self.assertEqual(len(alerts), 1)
        self.assertIn(f"account {self.user.pk}", alerts[0].subject)
        self.assertIn("(7/5)", alerts[0].subject)
        self.assertNotIn("alice@example.com", alerts[0].body)
        self.assertEqual(Line.objects.filter(owner=self.user, status=Line.Status.ACTIVE).count(), 7)

    def test_new_alert_only_when_the_count_rises(self):
        self.give(self.user, 6)
        capacity.flag_over_limit_accounts()
        self.give(self.user, 1)
        self.assertEqual(capacity.flag_over_limit_accounts(), 1)
        self.assertEqual(len(self.alerts()), 2)

    def test_terminated_lines_and_overrides_are_respected(self):
        self.give(self.user, 5)
        self.give(self.user, 3, status=Line.Status.TERMINATED)
        self.give(self.other, 7)
        LineCapOverride.objects.create(owner=self.other, max_lines=8, reason="business account")
        self.assertEqual(capacity.over_limit_accounts(), [])

    def test_a_lower_override_is_respected_too(self):
        self.give(self.user, 3)
        LineCapOverride.objects.create(owner=self.user, max_lines=2, reason="restricted")
        self.assertEqual([pk for pk, _ in capacity.over_limit_accounts()], [self.user.pk])

    def test_over_limit_account_cannot_add_more(self):
        self.give(self.user, 6)
        with self.assertRaises(capacity.CapacityExceeded):
            capacity.reserve_for_checkout(self.user, 1, "CHK-X")
        with self.assertRaises(capacity.CapacityExceeded):
            capacity.acquire_hold(self.user)

    def test_runs_in_the_existing_cron(self):
        from io import StringIO

        from django.core.management import call_command

        self.give(self.user, 6)
        out = StringIO()
        call_command("release_expired_line_holds", stdout=out)
        self.assertIn("flagged 1 account(s) over the line limit", out.getvalue())


@override_settings(MAX_CONSUMER_LINES=5)
class LinesListTests(TestCase):
    URL = "/api/v1/lines/"

    def setUp(self):
        self.user = User.objects.create_user("alice", "alice@example.com", "pw")
        self.plan = Plan.objects.create(name="Max 30GB", price=Decimal("15"), duration_days=30,
                                        data_allowance="30GB", transatelID="TSL")
        self.client = APIClient()
        self.client.force_authenticate(self.user)

    def test_requires_login(self):
        self.assertEqual(APIClient().get(self.URL).status_code, 401)

    def test_lists_own_lines_with_transfer_and_capacity(self):
        sim = Sim.objects.create(iccid="8944000000000001234", type_of_sim="eUICC")
        line = Line.objects.create(owner=self.user, sim=sim, plan=self.plan, term="12M",
                                   status=Line.Status.ACTIVE, current_msisdn="447700900001")
        PortRequest.objects.create(line=line, code_type="PAC", status=PortRequest.Status.INVALIDATED)
        PortRequest.objects.create(line=line, code_type="PAC", status=PortRequest.Status.PENDING,
                                   encrypted_code="secret", portability_msisdn="447700900123")
        Line.objects.create(owner=self.user, status=Line.Status.CANCELLED)
        Line.objects.create(owner=User.objects.create_user("bob", "b@example.com", "pw"),
                            status=Line.Status.ACTIVE)

        body = self.client.get(self.URL).json()

        self.assertEqual(len(body["lines"]), 1)
        item = body["lines"][0]
        self.assertEqual(item["msisdn"], "447700900001")
        # Original keys unchanged; plan change (Screen 1) adds verified-only fields, null here.
        self.assertEqual({k: item["plan"][k] for k in ("id", "name", "data_allowance")},
                         {"id": self.plan.pk, "name": "Max 30GB", "data_allowance": "30GB"})
        self.assertEqual([item["plan"][k] for k in ("price", "minutes", "texts", "plan_version")], [None] * 4)
        self.assertEqual(item["sim"], {"type": "esim", "iccid_last4": "1234"})
        self.assertEqual(item["port_request"]["status"], "PENDING")  # newest
        self.assertNotIn("secret", str(body))
        self.assertEqual(body["capacity"], {"used": 1, "limit": 5, "remaining": 4})

    def test_paid_order_without_line_shows_as_pending(self):
        AddLineOrder.objects.create(
            owner=self.user, plan=self.plan, term="30D", sim_type="esim", switch_choice="none",
            total_gross=Decimal("15"), vat_amount=Decimal("2.50"), payment_status="paid",
            fulfilment_status="failed",
        )
        AddLineOrder.objects.create(
            owner=self.user, plan=self.plan, term="30D", sim_type="esim", switch_choice="none",
            total_gross=Decimal("15"), vat_amount=Decimal("2.50"), fulfilment_status="cancelled",
        )
        body = self.client.get(self.URL).json()
        self.assertEqual(body["lines"], [])
        self.assertEqual(len(body["pending_orders"]), 1)
        self.assertIn("finishing setting up", body["pending_orders"][0]["message"])
