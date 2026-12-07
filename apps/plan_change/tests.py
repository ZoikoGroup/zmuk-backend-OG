"""Change or upgrade plan (CTO v1.0 §06 tests, Addendum V1.1 §05 gates 04–07)."""

from datetime import timedelta
from decimal import Decimal
from io import StringIO
from unittest import mock

from cryptography.fernet import Fernet
from django.contrib.auth.models import Group, User
from django.core import mail
from django.core.cache import cache
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from apps.add_line.models import Line, PortRequest
from apps.add_line.services import porting
from apps.line_ledger import services as ledger
from apps.line_ledger.models import LineCommercialRecord as Record
from apps.plan_change.models import (
    PlanChangeConsent, PlanChangeDocumentOpen, PlanChangePolicy, PlanChangeQuote, PlanChangeRequest, PlanChangeRule,
    PlanChangeSupplierCommand,
)
from apps.plan_change.services import content, transitions
from apps.plan_change.services.gate import PlanChangeError, uk_today
from apps.plans.models import Plan
from apps.sim_change.models import LineOperationLock

S = PlanChangeRequest.Status
CONSENT_VERSION = "2026-12-test"
# Journey logic tests run without the pilot allowlist; PilotScopeTests cover it.
LIVE = override_settings(PLAN_CHANGE_ENABLED=True, PLAN_CHANGE_PILOT_ONLY=False,
                         PLAN_CHANGE_CONSENT_VERSION=CONSENT_VERSION)
PILOT = override_settings(PLAN_CHANGE_MANUAL_PILOT_ENABLED=True)


def approved_content():
    """Pretend Legal has approved the consent wording and the contract pack."""
    return [
        mock.patch.dict(content.CONSENT_WORDING, {CONSENT_VERSION: "I agree to change my plan."}),
        mock.patch.object(content, "documents_available", lambda mode: True),
    ]


def staff(name, *groups):
    user = User.objects.create_user(name, f"{name}@example.com", "pw-123456", is_staff=True)
    for group in groups:
        user.groups.add(Group.objects.get(name=group))
    return User.objects.get(pk=user.pk)


class PlanChangeTestCase(TestCase):
    def setUp(self):
        cache.clear()  # throttle counters live in the cache
        self.today = uk_today()
        self.customer = User.objects.create_user("cust", "cust@example.com", "pw")
        self.small = Plan.objects.create(name="Plus 3GB", price=Decimal("7"), price_24=Decimal("7.00"),
                                         price_12=Decimal("8.00"), price_30=Decimal("9.00"), duration_days=30)
        self.big = Plan.objects.create(name="Max 30GB", price=Decimal("17"), price_24=Decimal("16.99"),
                                       price_12=Decimal("18.00"), price_30=Decimal("20.00"), duration_days=30)
        self.line = Line.objects.create(owner=self.customer, plan=self.small, term="24M", status=Line.Status.ACTIVE,
                                        current_msisdn="447700900918")
        self.renewal = self.today + timedelta(days=10)
        self.contract_end = self.today + timedelta(days=400)
        self.record = ledger.prove_all_with(Record(
            line=self.line, version=1, state=Record.State.VERIFIED, source=Record.Source.FINANCE_ENTRY,
            evidence_reference="INV-1", evidence_note="test", plan=self.small, term="24M",
            billing_period="month", recurring_price=Decimal("5.66"), list_price=Decimal("7.00"),
            discount_kind="public_sector", discount_scope="recurring", discount_amount=Decimal("1.34"),
            vat_rate_percent=Decimal("20"), prices_include_vat=True,
            contract_start=self.today - timedelta(days=330), contract_end=self.contract_end,
            next_renewal_date=self.renewal, effective_from=self.today - timedelta(days=330),
        ), "INV-1")
        self.record.save()
        self.policy = PlanChangePolicy.objects.create(
            version="test-1", policy_text="Upgrades any time; downgrades at the end of your minimum term.",
            new_contract_message="This starts a new minimum term.",
            state=PlanChangePolicy.State.PUBLISHED, effective_from=self.today - timedelta(days=1),
        )
        R = PlanChangeRule
        R.objects.create(policy=self.policy, from_term="24M", to_plan=self.big, to_term="24M", allowed=True,
                         timing=R.Timing.NEXT_RENEWAL, contract_treatment=R.ContractTreatment.KEEP_END_DATE,
                         charges_not_applicable=True)
        R.objects.create(policy=self.policy, from_term="24M", to_plan=self.big, to_term="12M", allowed=True,
                         timing=R.Timing.NEXT_RENEWAL, contract_treatment=R.ContractTreatment.NEW_CONTRACT)
        R.objects.create(policy=self.policy, from_plan=self.big, to_plan=self.small, to_term="24M", allowed=False,
                         reason_code="downgrade_in_contract",
                         customer_reason="Cheaper plans aren't available until your contract ends.")
        self.client = APIClient()
        self.client.force_authenticate(self.customer)
        self.ops = staff("ops", "Plan change: Operations")
        self.finance = staff("fin", "Plan change: Finance billing approver")

    # API helpers
    def url(self, suffix, line=None):
        return f"/api/v1/lines/{(line or self.line).uuid}/change-plan/{suffix}"

    def quote(self, plan=None, term="24M", client=None):
        return (client or self.client).post(self.url("quote/"), {"plan_id": (plan or self.big).pk, "term": term},
                                            format="json")

    def submit(self, quote_body, key="key-00000001", client=None, **overrides):
        data = {"quote_id": quote_body["quote_id"], "quote_token": quote_body["quote_token"],
                "consent_version": quote_body["consent_version"],
                "documents_opened": ["contract_summary", "contract_information"], **overrides}
        return (client or self.client).post(self.url(""), data, format="json", HTTP_IDEMPOTENCY_KEY=key)

    def open_documents(self, quote_id):
        quote = PlanChangeQuote.objects.get(reference=quote_id)
        for doc_type in content.REQUIRED_DOCUMENTS:
            PlanChangeDocumentOpen.objects.create(quote=quote, document_type=doc_type, document_version="CS-1")

    def live_change(self):
        """A real, scheduled change (Legal content mocked as approved)."""
        patches = approved_content()
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        body = self.quote().json()
        self.open_documents(body["quote_id"])
        response = self.submit(body)
        self.assertEqual(response.status_code, 201, response.content)
        return PlanChangeRequest.objects.get(reference=response.json()["reference"])

    def to_work_started(self, change):
        PlanChangeRequest.objects.filter(pk=change.pk).update(cancel_cutoff_at=timezone.now() - timedelta(minutes=1))
        transitions.process_due()
        change.refresh_from_db()
        return change


class GateTests(PlanChangeTestCase):
    def test_switch_off_means_not_available(self):
        for response in (self.client.get(self.url("eligible/")), self.quote(), self.submit(
                {"quote_id": "x", "quote_token": "x", "consent_version": "x"})):
            self.assertEqual(response.status_code, 503)
            self.assertEqual(response.json()["code"], "PLAN_CHANGE_UNAVAILABLE")

    @LIVE
    def test_another_customers_line_is_404(self):
        other = Line.objects.create(owner=User.objects.create_user("bob"), status=Line.Status.ACTIVE)
        self.assertEqual(self.client.get(self.url("eligible/", line=other)).status_code, 404)
        self.assertEqual(self.quote_for(other).status_code, 404)

    def quote_for(self, line):
        return self.client.post(self.url("quote/", line=line), {"plan_id": self.big.pk, "term": "24M"}, format="json")


@LIVE
class EligibleTests(PlanChangeTestCase):
    def test_plans_listed_with_reasons_never_hidden(self):
        data = self.client.get(self.url("eligible/")).json()
        self.assertTrue(data["can_change_plan"])
        self.assertEqual(data["current_price"], "5.66")
        by_key = {(p["id"], p["term"]): p for p in data["plans"]}
        upgrade = by_key[(self.big.pk, "24M")]
        self.assertTrue(upgrade["eligible"])
        # Compared with what the customer actually pays (discounted), not the catalogue (A5).
        self.assertEqual(upgrade["price_difference"], "11.33")
        current = by_key[(self.small.pk, "24M")]
        self.assertEqual((current["eligible"], current["reason"]["code"]), (False, "plan_unchanged"))
        not_offered = by_key[(self.small.pk, "12M")]
        self.assertFalse(not_offered["eligible"])
        self.assertEqual(not_offered["reason"]["code"], "not_offered")
        self.assertIsNone(data["hidden_reason"])
        self.assertEqual(data["policy_text"], self.policy.policy_text)
        self.assertIn("24M", data["terms_available"])

    def test_downgrade_reason_from_policy(self):
        Line.objects.filter(pk=self.line.pk).update(plan=self.big)
        data = self.client.get(self.url("eligible/?term=24M")).json()
        downgrade = next(p for p in data["plans"] if p["id"] == self.small.pk)
        self.assertEqual(downgrade["reason"]["code"], "downgrade_in_contract")
        self.assertIn("contract ends", downgrade["reason"]["message"])

    def test_owned_line_without_verified_price_is_viewable_but_not_quotable(self):
        # Gate 04: uncertain commercial data → no invented quote.
        Record.objects.filter(pk=self.record.pk).update(next_renewal_date=None)
        data = self.client.get(self.url("eligible/")).json()
        self.assertFalse(data["can_change_plan"])
        self.assertFalse(data["commercial_data"]["available"])
        self.assertTrue(all(not p["eligible"] for p in data["plans"]))
        response = self.quote()
        self.assertEqual((response.status_code, response.json()["code"]), (409, "CONTACT_SUPPORT"))
        self.assertFalse(PlanChangeQuote.objects.exists())

    def test_no_ledger_record_never_shows_zero(self):
        Record.objects.filter(pk=self.record.pk).update(state=Record.State.SUPERSEDED)
        data = self.client.get(self.url("eligible/")).json()
        self.assertIsNone(data["current_price"])
        self.assertTrue(all(p["price_difference"] is None for p in data["plans"]))

    def test_unpublished_policy_means_not_available(self):
        PlanChangePolicy.objects.filter(pk=self.policy.pk).update(state=PlanChangePolicy.State.DRAFT)
        data = self.client.get(self.url("eligible/")).json()
        self.assertFalse(data["can_change_plan"])
        self.assertEqual(self.quote().json()["code"], "NOT_AVAILABLE")


@LIVE
class QuoteTests(PlanChangeTestCase):
    def test_same_term_upgrade_keeps_end_date_and_starts_at_renewal(self):
        response = self.quote()
        self.assertEqual(response.status_code, 201)
        body = response.json()
        self.assertTrue(body["quote_id"].startswith("CQ-"))
        self.assertEqual(body["start_date"], self.renewal.isoformat())
        self.assertFalse(body["new_contract"])
        self.assertIsNone(body["new_contract_message"])
        self.assertEqual(body["to"]["contract_end"], self.contract_end.isoformat())
        self.assertEqual(body["charges"]["due_today"], "0.00")
        self.assertEqual((body["from"]["price"], body["to"]["price"]), ("5.66", "16.99"))
        self.assertEqual(body["line"]["msisdn_masked"], "•••••••••918")
        # Legal content not approved: shown but not confirmable online.
        self.assertFalse(body["self_service_allowed"])
        self.assertEqual(body["blocked_reason"]["code"], "DOCUMENTS_UNAVAILABLE")

    def test_unknown_charges_are_null_and_block_self_service(self):
        body = self.quote(term="12M").json()
        self.assertIsNone(body["charges"]["early_exit_charge"])
        self.assertIsNone(body["charges"]["due_today"])
        self.assertEqual(body["blocked_reason"]["code"], "CHARGES_UNKNOWN")

    def test_new_term_is_a_new_contract_with_explicit_dates(self):
        body = self.quote(term="12M").json()
        self.assertTrue(body["new_contract"])
        self.assertEqual(body["new_contract_message"], self.policy.new_contract_message)
        self.assertEqual(body["to"]["contract_start"], self.renewal.isoformat())
        self.assertEqual(body["to"]["contract_end"],
                         (self.renewal.replace(year=self.renewal.year + 1) - timedelta(days=1)).isoformat())

    def test_errors(self):
        self.assertEqual(self.quote(plan=self.small).json()["code"], "PLAN_UNCHANGED")
        self.assertEqual(self.quote(plan=self.small, term="12M").json()["code"], "PLAN_NOT_AVAILABLE")
        self.assertEqual(self.quote(term="99X").json()["code"], "TERM_INVALID")
        Line.objects.filter(pk=self.line.pk).update(status=Line.Status.SUSPENDED)
        self.assertEqual(self.quote().json()["code"], "LINE_NOT_ELIGIBLE")

    def test_renewal_inside_the_cutoff_cannot_be_scheduled(self):
        Record.objects.filter(pk=self.record.pk).update(next_renewal_date=self.today + timedelta(days=1))
        self.assertEqual(self.quote().json()["code"], "CONTACT_SUPPORT")


@LIVE
class SubmitTests(PlanChangeTestCase):
    def setUp(self):
        super().setUp()
        for p in approved_content():
            p.start()
            self.addCleanup(p.stop)
        self.body = self.quote().json()
        self.assertTrue(self.body["self_service_allowed"], self.body)
        self.open_documents(self.body["quote_id"])

    def test_accept_schedules_and_locks_the_line(self):
        response = self.submit(self.body)
        self.assertEqual(response.status_code, 201, response.content)
        data = response.json()
        self.assertTrue(data["reference"].startswith("CH-"))
        self.assertEqual((data["status"], data["internal_status"]), ("scheduled", "SCHEDULED"))
        self.assertTrue(data["can_cancel"])
        self.assertEqual(data["bill"], {"this_bill": "5.66", "from_date": self.renewal.isoformat(),
                                        "new_price": "16.99", "change_per_month": "11.33"})
        change = PlanChangeRequest.objects.get()
        lock = LineOperationLock.objects.get(line=self.line, released_at__isnull=True)
        self.assertEqual((lock.operation, lock.reference), ("plan_change", change.reference))
        consent = PlanChangeConsent.objects.get()
        self.assertEqual(consent.consent_version, CONSENT_VERSION)
        self.assertEqual([d["type"] for d in consent.documents], list(content.REQUIRED_DOCUMENTS))
        self.assertIsNotNone(PlanChangeQuote.objects.get().used_at)

    def test_double_submit_returns_the_same_change(self):
        first = self.submit(self.body).json()
        second = self.submit(self.body)
        self.assertEqual(second.json()["reference"], first["reference"])
        self.assertEqual(PlanChangeRequest.objects.count(), 1)

    def test_quote_is_single_use(self):
        self.submit(self.body)
        self.assertEqual(self.submit(self.body, key="key-00000002").json()["code"], "QUOTE_USED")

    def test_quote_tied_to_its_line(self):
        other = Line.objects.create(owner=self.customer, plan=self.small, term="24M", status=Line.Status.ACTIVE)
        data = {"quote_id": self.body["quote_id"], "quote_token": self.body["quote_token"],
                "consent_version": CONSENT_VERSION, "documents_opened": list(content.REQUIRED_DOCUMENTS)}
        response = self.client.post(self.url("", line=other), data, format="json", HTTP_IDEMPOTENCY_KEY="key-0000000x")
        self.assertEqual(response.json()["code"], "QUOTE_INVALID")

    def test_expired_tampered_and_changed_quotes(self):
        self.assertEqual(self.submit(self.body, quote_token="forged").json()["code"], "QUOTE_INVALID")
        Plan.objects.filter(pk=self.big.pk).update(price_24=Decimal("17.99"))
        self.assertEqual(self.submit(self.body, key="key-00000003").json()["code"], "QUOTE_CHANGED")
        PlanChangeQuote.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
        self.assertEqual(self.submit(self.body, key="key-00000004").json()["code"], "QUOTE_EXPIRED")

    def test_consent_and_documents_required(self):
        self.assertEqual(self.submit(self.body, consent_version="old").json()["code"], "CONSENT_VERSION_MISMATCH")
        self.assertEqual(self.submit(self.body, key="key-00000005", documents_opened=["contract_summary"])
                         .json()["code"], "DOCUMENTS_NOT_OPENED")
        PlanChangeDocumentOpen.objects.all().delete()
        self.assertEqual(self.submit(self.body, key="key-00000006").json()["code"], "DOCUMENTS_NOT_OPENED")

    def test_idempotency_key_required(self):
        response = self.client.post(self.url(""), {"quote_id": "x"}, format="json")
        self.assertEqual(response.json()["code"], "IDEMPOTENCY_KEY_REQUIRED")


@LIVE
class ConcurrencyTests(PlanChangeTestCase):
    """Gate 05: overlapping PAC/STAC, SIM change and plan change can't conflict."""

    def test_sim_change_in_progress_blocks_plan_change(self):
        LineOperationLock.objects.create(line=self.line, operation="sim_type_change", reference="case-1")
        data = self.client.get(self.url("eligible/")).json()
        self.assertEqual(data["change_block_reason"]["code"], "line_busy")
        self.assertIn("SIM type change", data["change_block_reason"]["message"])
        self.assertEqual(self.quote().json()["code"], "LINE_NOT_ELIGIBLE")

    def test_open_transfer_blocks_plan_change(self):
        PortRequest.objects.create(line=self.line, code_type="PAC", portability_msisdn="447700900999")
        self.assertEqual(self.quote().json()["code"], "LINE_NOT_ELIGIBLE")

    @override_settings(PAC_ENCRYPTION_KEY=Fernet.generate_key().decode())
    def test_scheduled_plan_change_blocks_new_transfer_and_second_change(self):
        self.live_change()
        with self.assertRaises(porting.PortError) as ctx:
            porting.create_request(self.customer, self.line, code_type="PAC", code="ABC123456", msisdn="07700900123")
        self.assertEqual(ctx.exception.code, "LINE_OPERATION_IN_PROGRESS")
        self.assertEqual(self.client.get(self.url("eligible/")).json()["change_block_reason"]["code"],
                         "change_scheduled")


@LIVE
@PILOT
class LifecycleTests(PlanChangeTestCase):
    """Gate 06: out-of-order confirmations and future dates never make a premature EFFECTIVE."""

    def test_cancel_before_cutoff_releases_the_line(self):
        change = self.live_change()
        response = self.client.post(f"/api/v1/change-plan/{change.reference}/cancel/")
        self.assertEqual(response.json()["status"], "cancelled")
        self.assertIn("stays as it is", response.json()["message"])
        self.assertFalse(LineOperationLock.objects.filter(released_at__isnull=True).exists())

    def test_work_starts_at_cutoff_and_cancel_closes(self):
        change = self.to_work_started(self.live_change())
        self.assertEqual((change.status, change.supplier_state, change.billing_state),
                         (S.SCHEDULED, "waiting", "waiting"))
        self.assertEqual(PlanChangeSupplierCommand.objects.get().status, "PENDING")
        response = self.client.post(f"/api/v1/change-plan/{change.reference}/cancel/")
        self.assertEqual(response.json()["code"], "CANCEL_NOT_ALLOWED")

    def test_both_confirmed_before_date_stays_scheduled_then_becomes_effective(self):
        change = self.to_work_started(self.live_change())
        transitions.approve_billing(change, actor=self.finance, evidence="LEDGER-1")  # billing first
        transitions.confirm_network(change, actor=self.ops, evidence="AURIGA-77")
        change.refresh_from_db()
        self.assertEqual(change.status, S.SCHEDULED)  # date not reached (B3)
        self.line.refresh_from_db()
        self.assertEqual(self.line.plan, self.small)

        PlanChangeRequest.objects.filter(pk=change.pk).update(effective_date=self.today)
        transitions.process_due()
        change.refresh_from_db()
        self.assertEqual(change.status, S.EFFECTIVE)
        self.line.refresh_from_db()
        self.assertEqual((self.line.plan, self.line.term), (self.big, "24M"))
        new = Record.objects.get(line=self.line, state=Record.State.VERIFIED)
        self.assertEqual((new.source, new.recurring_price, new.discount_kind, new.reviewed_by),
                         ("plan_change", Decimal("16.99"), "none", self.finance))  # discount not carried over
        self.assertIsNone(new.next_renewal_date)  # left for Finance to verify
        self.assertFalse(LineOperationLock.objects.filter(released_at__isnull=True).exists())
        self.assertEqual(self.client.get(f"/api/v1/change-plan/{change.reference}/").json()["status"], "effective")

    def test_network_confirmed_billing_pending(self):
        change = self.to_work_started(self.live_change())
        PlanChangeRequest.objects.filter(pk=change.pk).update(effective_date=self.today)
        transitions.confirm_network(change, actor=self.ops, evidence="AURIGA-77")
        change.refresh_from_db()
        self.assertEqual(change.status, S.BILLING_PENDING)
        view = self.client.get(f"/api/v1/change-plan/{change.reference}/").json()
        self.assertEqual(view["status"], "processing")
        self.assertEqual(view["confirmations"], {"network_partner": "confirmed", "billing": "waiting"})
        self.assertEqual([s["state"] for s in view["steps"]], ["done", "done", "done", "current", "pending"])
        transitions.approve_billing(change, actor=self.finance, evidence="LEDGER-1")
        change.refresh_from_db()
        self.assertEqual(change.status, S.EFFECTIVE)

    def test_billing_approved_network_pending(self):
        change = self.to_work_started(self.live_change())
        PlanChangeRequest.objects.filter(pk=change.pk).update(effective_date=self.today)
        transitions.approve_billing(change, actor=self.finance, evidence="LEDGER-1")
        change.refresh_from_db()
        self.assertEqual(change.status, S.SUPPLIER_PENDING)

    def test_roles_evidence_and_pilot_window(self):
        change = self.to_work_started(self.live_change())
        with self.assertRaises(PlanChangeError):
            transitions.approve_billing(change, actor=self.ops, evidence="x")  # Ops can't approve billing
        with self.assertRaises(PlanChangeError):
            transitions.confirm_network(change, actor=self.finance, evidence="x")  # Finance can't confirm network
        with self.assertRaises(PlanChangeError) as ctx:
            transitions.confirm_network(change, actor=self.ops, evidence=" ")
        self.assertEqual(ctx.exception.code, "EVIDENCE_REQUIRED")
        with override_settings(PLAN_CHANGE_MANUAL_PILOT_ENABLED=False), self.assertRaises(PlanChangeError) as ctx:
            transitions.confirm_network(change, actor=self.ops, evidence="AURIGA-1")
        self.assertEqual(ctx.exception.code, "SUPPLIER_CHANGES_PAUSED")

    def test_network_failure_goes_to_review_then_fails_with_plan_unchanged(self):
        change = self.to_work_started(self.live_change())
        transitions.network_failed(change, actor=self.ops, reason="Auriga rejected the package")
        change.refresh_from_db()
        self.assertEqual(change.status, S.MANUAL_REVIEW)
        self.assertEqual(self.client.get(f"/api/v1/change-plan/{change.reference}/").json()["status"], "under_review")
        transitions.mark_failed(change, actor=self.ops, reason="Customer contacted; not proceeding")
        change.refresh_from_db()
        self.assertEqual(change.status, S.FAILED)
        self.line.refresh_from_db()
        self.assertEqual(self.line.plan, self.small)
        self.assertFalse(LineOperationLock.objects.filter(released_at__isnull=True).exists())

    def test_line_changed_meanwhile_goes_to_review_not_effective(self):
        change = self.to_work_started(self.live_change())
        Line.objects.filter(pk=self.line.pk).update(plan=self.big)
        PlanChangeRequest.objects.filter(pk=change.pk).update(effective_date=self.today)
        transitions.approve_billing(change, actor=self.finance, evidence="LEDGER-1")
        transitions.confirm_network(change, actor=self.ops, evidence="AURIGA-1")
        change.refresh_from_db()
        self.assertEqual(change.status, S.MANUAL_REVIEW)

    def test_command_runs(self):
        out = StringIO()
        call_command("process_plan_changes", stdout=out)
        self.assertIn("Started work on 0", out.getvalue())


class DryRunTests(PlanChangeTestCase):
    """Gate 07: dry runs have no real customer, supplier, billing or notification effect."""

    def setUp(self):
        super().setUp()
        self.tester = staff("tester", "Plan change: Dry-run tester")
        Line.objects.filter(pk=self.line.pk).update(owner=self.tester)
        self.client.force_authenticate(self.tester)

    def test_full_dry_run_changes_nothing(self):
        body = self.quote().json()
        self.assertTrue(body["dry_run"])
        self.assertTrue(body["self_service_allowed"])  # documents / consent simulated
        self.assertEqual(body["consent_version"], content.DRY_RUN_CONSENT_VERSION)
        response = self.submit(body)
        self.assertEqual(response.status_code, 201, response.content)
        change = PlanChangeRequest.objects.get()
        self.assertTrue(change.dry_run)
        self.assertFalse(LineOperationLock.objects.exists())  # never holds the real line

        change = self.to_work_started(change)
        self.assertFalse(PlanChangeSupplierCommand.objects.exists())
        PlanChangeRequest.objects.filter(pk=change.pk).update(effective_date=self.today)
        # Pilot window off: still allowed for a dry run, because nothing is real.
        transitions.confirm_network(change, actor=self.ops, evidence="DRY")
        transitions.approve_billing(change, actor=self.finance, evidence="DRY")
        change.refresh_from_db()
        self.assertEqual(change.status, S.EFFECTIVE)
        self.line.refresh_from_db()
        self.assertEqual(self.line.plan, self.small)  # line untouched
        self.assertEqual(Record.objects.filter(line=self.line).count(), 1)  # ledger untouched
        self.assertEqual(len(mail.outbox), 0)
        self.assertTrue(all(e.dry_run for e in change.events.all()))

    def test_dry_run_does_not_block_a_real_request(self):
        self.submit(self.quote().json())
        Line.objects.filter(pk=self.line.pk).update(owner=self.customer)
        self.client.force_authenticate(self.customer)
        with LIVE:
            data = self.client.get(self.url("eligible/")).json()
        self.assertIsNone(data["change_block_reason"])

    def test_without_the_permission_nothing_is_available(self):
        self.client.force_authenticate(self.customer)
        Line.objects.filter(pk=self.line.pk).update(owner=self.customer)
        self.assertEqual(self.quote().status_code, 503)


@LIVE
@PILOT
class AdminTests(PlanChangeTestCase):
    def test_ops_queue_confirm_network_through_admin(self):
        change = self.to_work_started(self.live_change())
        PlanChangeRequest.objects.filter(pk=change.pk).update(network_evidence="AURIGA-9")
        self.ops.is_superuser = False
        self.client.force_login(self.ops)
        url = "/admin/plan_change/planchangerequest/"
        self.assertEqual(self.client.get(url).status_code, 200)
        self.client.post(url, {"action": "confirm_network", "_selected_action": [change.pk]})
        change.refresh_from_db()
        self.assertEqual(change.supplier_state, "confirmed")

    def test_policy_problems(self):
        draft = PlanChangePolicy.objects.create(version="draft-2")
        PlanChangeRule.objects.create(policy=draft, from_term="24M", to_plan=self.big, to_term="12M", allowed=True,
                                      timing="next_renewal", contract_treatment="keep_end_date")
        PlanChangeRule.objects.create(policy=draft, to_plan=self.small, to_term="24M", allowed=False)
        problems = " | ".join(draft.content_problems())
        self.assertIn("policy_text", problems)
        self.assertIn("same term", problems)
        self.assertIn("approved customer reason", problems)

    def test_roles(self):
        names = set(Group.objects.filter(name__startswith="Plan change:").values_list("name", flat=True))
        self.assertEqual(len(names), 5)


# ── CTO Addendum V1.2 (go-live decision) ────────────────────────────────


def pilot(user_ids="", line_ids="", **extra):
    return override_settings(PLAN_CHANGE_ENABLED=True, PLAN_CHANGE_PILOT_ONLY=True,
                             PLAN_CHANGE_PILOT_USER_IDS=user_ids, PLAN_CHANGE_PILOT_LINE_IDS=line_ids,
                             PLAN_CHANGE_CONSENT_VERSION=CONSENT_VERSION, **extra)


class PilotScopeTests(PlanChangeTestCase):
    """QA-11: pilot allowlist enforced in the API even with the main switch ON."""

    def test_switch_on_with_empty_lists_denies_everyone(self):
        with pilot():
            self.assertEqual(self.client.get(self.url("eligible/")).status_code, 503)
            self.assertEqual(self.quote().status_code, 503)
            line = self.client.get("/api/v1/lines/").json()["lines"][0]
            self.assertEqual(line["change_block_reason"]["code"], "not_available")

    def test_account_listed_but_line_not_listed_is_denied(self):
        other_line = Line.objects.create(owner=self.customer, plan=self.small, term="24M",
                                         status=Line.Status.ACTIVE)
        with pilot(str(self.customer.pk), str(other_line.uuid)):
            self.assertEqual(self.quote().status_code, 503)

    def test_line_listed_but_account_not_listed_is_denied(self):
        with pilot("999", str(self.line.uuid)):
            self.assertEqual(self.quote().status_code, 503)

    def test_listed_account_and_line_can_quote_live(self):
        with pilot(str(self.customer.pk), str(self.line.uuid).upper()):
            response = self.quote()
            self.assertEqual(response.status_code, 201, response.content)
            self.assertFalse(response.json()["dry_run"])

    def test_too_many_pilot_lines_closes_the_pilot(self):
        lines = ",".join([str(self.line.uuid)] + [f"00000000-0000-0000-0000-{i:012d}" for i in range(10)])
        with pilot(str(self.customer.pk), lines):
            self.assertEqual(self.quote().status_code, 503)

    def test_dry_run_tester_outside_the_pilot_still_gets_dry_run_only(self):
        tester = staff("tester", "Plan change: Dry-run tester")
        Line.objects.filter(pk=self.line.pk).update(owner=tester)
        self.client.force_authenticate(tester)
        with pilot():
            self.assertTrue(self.quote().json()["dry_run"])


@LIVE
class SchedulerSafetyTests(PlanChangeTestCase):
    """QA-13: failures are isolated, bounded and end in the exception queue."""

    def test_one_failing_change_does_not_stop_the_run_and_goes_to_review_at_the_limit(self):
        change = self.live_change()
        PlanChangeRequest.objects.filter(pk=change.pk).update(cancel_cutoff_at=timezone.now() - timedelta(minutes=1))
        with mock.patch.object(transitions, "start_supplier_work", side_effect=RuntimeError("db hiccup")):
            for attempt in range(1, 4):
                result = transitions.process_due()
                self.assertEqual(result["failed"], 1)
        change.refresh_from_db()
        self.assertEqual((change.status, change.scheduler_failures), (S.MANUAL_REVIEW, 3))
        self.assertIn("Scheduler failed 3 times", change.status_reason)
        self.assertEqual(result["sent_to_review"], 1)

    def test_success_resets_the_failure_count(self):
        change = self.live_change()
        PlanChangeRequest.objects.filter(pk=change.pk).update(
            cancel_cutoff_at=timezone.now() - timedelta(minutes=1), scheduler_failures=2)
        transitions.process_due()
        change.refresh_from_db()
        self.assertEqual((change.supplier_state, change.scheduler_failures), ("waiting", 0))

    def test_repeated_runs_create_one_work_item(self):
        change = self.live_change()
        PlanChangeRequest.objects.filter(pk=change.pk).update(cancel_cutoff_at=timezone.now() - timedelta(minutes=1))
        for _ in range(3):
            transitions.process_due()
        self.assertEqual(PlanChangeSupplierCommand.objects.filter(request=change).count(), 1)

    def test_overlapping_run_does_nothing(self):
        from contextlib import contextmanager

        @contextmanager
        def busy(name):
            yield False

        out = StringIO()
        with mock.patch("apps.plan_change.management.commands.process_plan_changes.single_run", busy), \
                mock.patch.object(transitions, "process_due") as process:
            call_command("process_plan_changes", stdout=out)
        process.assert_not_called()
        self.assertIn("Another run is still in progress", out.getvalue())


@LIVE
class StuckLockTests(PlanChangeTestCase):
    """V1.2 §03: stuck locks are reported once, never released automatically."""

    def test_orphaned_lock_is_alerted_once_and_kept(self):
        from apps.sim_change.services import line_lock

        change = self.live_change()
        PlanChangeRequest.objects.filter(pk=change.pk).update(status=S.CANCELLED)  # ended without releasing
        mail.outbox.clear()
        self.assertEqual(line_lock.alert_stuck_locks(), 1)
        self.assertEqual(line_lock.alert_stuck_locks(), 0)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("locked", mail.outbox[0].subject)
        self.assertNotIn("cust@example.com", mail.outbox[0].body)
        lock = LineOperationLock.objects.get(reference=change.reference)
        self.assertIsNone(lock.released_at)
        self.assertIsNotNone(lock.stale_alerted_at)

    def test_change_scheduled_for_a_future_date_is_not_stuck(self):
        from apps.sim_change.services import line_lock

        change = self.live_change()
        PlanChangeRequest.objects.filter(pk=change.pk).update(updated_at=timezone.now() - timedelta(days=20))
        self.assertEqual(line_lock.alert_stuck_locks(), 0)

    def test_no_progress_after_the_limit_is_stuck(self):
        from apps.sim_change.services import line_lock

        change = self.live_change()
        PlanChangeRequest.objects.filter(pk=change.pk).update(status=S.SUPPLIER_PENDING, effective_date=self.today)
        lock = LineOperationLock.objects.get(reference=change.reference)
        self.assertEqual(line_lock.stuck_reason(lock), "")
        PlanChangeRequest.objects.filter(pk=change.pk).update(updated_at=timezone.now() - timedelta(hours=73))
        self.assertIn("no progress", line_lock.stuck_reason(lock))
