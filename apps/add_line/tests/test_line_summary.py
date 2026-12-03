"""Lines list fields for Change or upgrade plan (Screen 1) and the nickname endpoint (C8)."""

from datetime import date, timedelta
from decimal import Decimal

from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from apps.add_line.models import Line, LineEvent
from apps.line_ledger import services as ledger
from apps.line_ledger.models import LineCommercialRecord as Record
from apps.plan_change.models import PlanChangePolicy, PlanChangeRule
from apps.plan_change.services.gate import uk_today
from apps.plan_change.services.line_summary import months_remaining
from apps.plans.models import Plan
from apps.sim_change.models import LineOperationLock

# Journey logic tests run without the pilot allowlist; the pilot scope has its own tests.
LIVE = override_settings(PLAN_CHANGE_ENABLED=True, PLAN_CHANGE_PILOT_ONLY=False)


class LinesListTests(TestCase):
    def setUp(self):
        cache.clear()
        self.today = uk_today()
        self.user = User.objects.create_user("cust", "cust@example.com", "pw")
        self.plan = Plan.objects.create(name="Plus 3GB", price=Decimal("7"), price_24=Decimal("7.00"),
                                        data_allowance="3GB", duration_days=30)
        self.line = Line.objects.create(owner=self.user, plan=self.plan, term="24M", status=Line.Status.ACTIVE,
                                        current_msisdn="447700900918")
        self.client = APIClient()
        self.client.force_authenticate(self.user)

    def verified_record(self, **overrides):
        values = dict(
            line=self.line, version=1, state=Record.State.VERIFIED, source=Record.Source.FINANCE_ENTRY,
            evidence_reference="INV-1", evidence_note="test", term="24M", billing_period="month",
            recurring_price=Decimal("5.66"), vat_rate_percent=Decimal("20"), prices_include_vat=True,
            discount_kind="none", contract_start=self.today - timedelta(days=365),
            contract_end=self.today + timedelta(days=370), next_renewal_date=self.today + timedelta(days=10),
            effective_from=self.today - timedelta(days=365),
        )
        values.update(overrides)
        record = ledger.prove_all_with(Record(**values), "INV-1")
        record.save()
        return record

    def publish_policy(self):
        policy = PlanChangePolicy.objects.create(version="v1", policy_text="p", new_contract_message="n",
                                                 state=PlanChangePolicy.State.PUBLISHED,
                                                 effective_from=self.today - timedelta(days=1))
        big = Plan.objects.create(name="Max", price=Decimal("17"), price_24=Decimal("16.99"), duration_days=30)
        PlanChangeRule.objects.create(policy=policy, from_term="24M", to_plan=big, to_term="24M", allowed=True,
                                      timing="next_renewal", contract_treatment="keep_end_date",
                                      charges_not_applicable=True)

    def get_line(self):
        return self.client.get("/api/v1/lines/").json()["lines"][0]

    def test_existing_fields_kept_and_unknowns_are_null(self):
        line = self.get_line()
        for key in ("id", "msisdn", "status", "source", "term", "sim", "order_reference", "port_request"):
            self.assertIn(key, line)
        self.assertEqual((line["plan"]["id"], line["plan"]["name"], line["plan"]["data_allowance"]),
                         (self.plan.pk, "Plus 3GB", "3GB"))
        self.assertIsNone(line["plan"]["price"])  # no verified price: never the catalogue
        self.assertIsNone(line["plan"]["minutes"])
        self.assertEqual(line["contract"], {"term": "24M", "start_date": None, "end_date": None,
                                            "months_remaining": None})
        self.assertIsNone(line["renewal_date"])
        self.assertIsNone(line["balance_owed"])  # never 0
        self.assertFalse(line["managed_by_account_holder"])
        self.assertIsNone(line["nickname"])

    def test_switch_off_means_not_available(self):
        line = self.get_line()
        self.assertFalse(line["can_change_plan"])
        self.assertEqual(line["change_block_reason"]["code"], "not_available")
        self.assertIsNone(line["pending_change"])

    @LIVE
    def test_verified_line_can_change(self):
        self.publish_policy()
        self.verified_record()
        line = self.get_line()
        self.assertTrue(line["can_change_plan"])
        self.assertIsNone(line["change_block_reason"])
        self.assertEqual(line["plan"]["price"], "5.66")
        self.assertEqual(line["renewal_date"], (self.today + timedelta(days=10)).isoformat())
        self.assertEqual(line["contract"]["months_remaining"], months_remaining(self.today + timedelta(days=370),
                                                                                self.today))

    @LIVE
    def test_owned_line_without_verified_data_is_listed_with_reason(self):
        self.publish_policy()
        line = self.get_line()
        self.assertFalse(line["can_change_plan"])
        self.assertEqual(line["change_block_reason"]["code"], "contact_support")

    @LIVE
    def test_block_reasons(self):
        self.publish_policy()
        self.verified_record()
        Line.objects.filter(pk=self.line.pk).update(status=Line.Status.SUSPENDED)
        self.assertEqual(self.get_line()["change_block_reason"]["code"], "suspended")
        Line.objects.filter(pk=self.line.pk).update(status=Line.Status.ACTIVE)
        LineOperationLock.objects.create(line=self.line, operation="sim_type_change", reference="c1")
        self.assertEqual(self.get_line()["change_block_reason"]["code"], "line_busy")

    @LIVE
    def test_pending_change_card(self):
        from apps.plan_change.models import PlanChangeQuote, PlanChangeRequest

        self.publish_policy()
        record = self.verified_record()
        policy = PlanChangePolicy.objects.get()
        quote = PlanChangeQuote.objects.create(
            owner=self.user, line=self.line, policy=policy, ledger_record=record, from_plan=self.plan,
            from_term="24M", to_plan=self.plan, to_term="24M", current_amount=Decimal("5.66"),
            proposed_amount=Decimal("16.99"), effective_date=self.today + timedelta(days=10), new_contract=False,
            self_service_allowed=True, body={"to": {"plan": "Max"}}, quote_hash="x",
            expires_at=self.today, used_at=self.today,
        )
        PlanChangeRequest.objects.create(
            owner=self.user, line=self.line, quote=quote, status="SCHEDULED",
            effective_date=self.today + timedelta(days=10), cancel_cutoff_at="2999-01-01T00:00:00Z",
        )
        line = self.get_line()
        self.assertEqual(line["change_block_reason"]["code"], "change_scheduled")
        self.assertEqual((line["pending_change"]["status"], line["pending_change"]["to_plan"],
                          line["pending_change"]["can_cancel"]), ("scheduled", "Max", True))

    def test_months_remaining(self):
        self.assertEqual(months_remaining(date(2027, 11, 14), date(2026, 11, 14)), 12)
        self.assertEqual(months_remaining(date(2027, 11, 13), date(2026, 11, 14)), 11)
        self.assertEqual(months_remaining(date(2026, 1, 1), date(2026, 11, 14)), 0)
        self.assertIsNone(months_remaining(None, date(2026, 11, 14)))


class NicknameTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = User.objects.create_user("cust", "cust@example.com", "pw")
        self.line = Line.objects.create(owner=self.user, status=Line.Status.ACTIVE)
        self.client = APIClient()
        self.client.force_authenticate(self.user)

    def patch(self, nickname, line=None):
        return self.client.patch(f"/api/v1/lines/{(line or self.line).uuid}/nickname/", {"nickname": nickname},
                                 format="json")

    def test_set_clean_and_clear(self):
        response = self.patch("  Sam’s   phone ")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["nickname"], "Sam’s phone")
        self.line.refresh_from_db()
        self.assertEqual(self.line.nickname, "Sam’s phone")
        self.assertEqual(self.client.get("/api/v1/lines/").json()["lines"][0]["nickname"], "Sam’s phone")
        event = LineEvent.objects.get(kind="nickname_changed")
        self.assertEqual((event.detail["nickname_before"], event.detail["nickname_after"]), ("", "Sam’s phone"))
        self.assertIsNone(self.patch("").json()["nickname"])

    def test_rejects_unsafe_or_long_values(self):
        for bad in ("<script>", "a" * 31, "---", "https://x.y/z", "x\u0000y"):
            with self.subTest(bad=bad):
                response = self.patch(bad)
                self.assertEqual((response.status_code, response.json()["code"]), (422, "NICKNAME_INVALID"))
        self.line.refresh_from_db()
        self.assertEqual(self.line.nickname, "")

    def test_other_accounts_line_is_404(self):
        other = Line.objects.create(owner=User.objects.create_user("bob"), status=Line.Status.ACTIVE)
        self.assertEqual(self.patch("Mine", line=other).status_code, 404)
        other.refresh_from_db()
        self.assertEqual(other.nickname, "")

    def test_unchanged_value_is_not_audited_twice(self):
        self.patch("Tablet")
        self.patch("Tablet")
        self.assertEqual(LineEvent.objects.filter(kind="nickname_changed").count(), 1)
