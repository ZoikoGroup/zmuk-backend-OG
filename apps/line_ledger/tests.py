"""Line commercial ledger (Change plan CTO v1.0 A5, Addendum V1.1 B1)."""

from datetime import date
from decimal import Decimal
from io import StringIO

from django.contrib.auth.models import Group, User
from django.core.management import call_command
from django.db import IntegrityError, transaction
from django.test import TestCase
from django.utils import timezone

from apps.add_line import signals
from apps.add_line.models import AddLineOrder, Line
from apps.line_ledger import services
from apps.line_ledger.models import ImmutableRecord, LineCommercialRecord as Record
from apps.plans.models import Plan

ENTRY, REVIEWER = "Ledger: Finance entry", "Ledger: Finance reviewer"


def staff(name, *groups):
    user = User.objects.create_user(name, f"{name}@example.com", "pw-123456", is_staff=True)
    for group in groups:
        user.groups.add(Group.objects.get(name=group))
    return User.objects.get(pk=user.pk)  # fresh object: no cached permissions


def evidence(**values):
    return dict(evidence_reference="INV-1001", evidence_note="Checked against the March invoice.", **values)


def complete_24m(**overrides):
    values = dict(
        term="24M", billing_period=Record.BillingPeriod.MONTH, recurring_price=Decimal("12.14"),
        vat_rate_percent=Decimal("20.00"), prices_include_vat=True, discount_kind=Record.DiscountKind.NONE,
        contract_start=date(2026, 1, 10), contract_end=date(2028, 1, 9), next_renewal_date=date(2026, 12, 10),
        effective_from=date(2026, 1, 10),
    )
    values.update(overrides)
    return evidence(**values)


class LedgerTestCase(TestCase):
    def setUp(self):
        self.customer = User.objects.create_user("cust", "cust@example.com", "pw")
        self.plan = Plan.objects.create(name="Plus", price=Decimal("10"), duration_days=30, transatelID="TSL")
        self.line = Line.objects.create(owner=self.customer, plan=self.plan, term="24M", status=Line.Status.ACTIVE)
        self.clerk = staff("clerk", ENTRY)
        self.reviewer = staff("reviewer", REVIEWER)

    def verified(self, **values):
        record = services.create_draft(self.line, entered_by=self.clerk, **(values or complete_24m()))
        services.submit(record, by=self.clerk)
        return services.approve(record, reviewer=self.reviewer)

    def order(self, line, paid=True, promo=None, term="12M"):
        quote = {
            "plan": {"id": self.plan.pk, "name": "Plus", "data_allowance": "10GB"},
            "term": term, "currency": "GBP", "monthly_price": "9.99", "promo": promo,
            "charge_today": "9.99", "vat_rate_percent": "20", "recurring_amount": "9.99",
            "first_renewal_date": "2027-01-02",
        }
        return AddLineOrder.objects.create(
            owner=self.customer, line=line, plan=self.plan, term=term, sim_type="esim", switch_choice="none",
            quote=quote, quote_hash="abc123", total_gross=Decimal("9.99"), vat_amount=Decimal("1.67"),
            payment_status="paid" if paid else "pending", paid_at=timezone.now() if paid else None,
        )


class FourEyesTests(LedgerTestCase):
    def test_entry_submit_and_second_person_approval(self):
        record = services.create_draft(self.line, entered_by=self.clerk, **complete_24m())
        self.assertEqual((record.state, record.version, record.source), ("draft", 1, "finance_entry"))
        record = services.submit(record, by=self.clerk)
        self.assertEqual(record.state, Record.State.PENDING_REVIEW)
        record = services.approve(record, reviewer=self.reviewer, note="Matches invoice.")
        self.assertEqual((record.state, record.reviewed_by), (Record.State.VERIFIED, self.reviewer))
        self.assertEqual(services.current(self.line), record)

    def test_author_can_never_approve_own_record(self):
        both = staff("both", ENTRY, REVIEWER)
        record = services.create_draft(self.line, entered_by=both, **complete_24m())
        services.submit(record, by=both)
        with self.assertRaises(services.LedgerError) as ctx:
            services.approve(record, reviewer=both)
        self.assertEqual(ctx.exception.code, "SAME_PERSON")

    def test_permissions_are_required(self):
        nobody = staff("nobody")
        with self.assertRaises(services.LedgerError):
            services.create_draft(self.line, entered_by=nobody, **complete_24m())
        record = services.create_draft(self.line, entered_by=self.clerk, **complete_24m())
        services.submit(record, by=self.clerk)
        with self.assertRaises(services.LedgerError) as ctx:
            services.approve(record, reviewer=staff("clerk2", ENTRY))  # entry role can't review
        self.assertEqual(ctx.exception.code, "PERMISSION_DENIED")

    def test_only_the_author_submits(self):
        record = services.create_draft(self.line, entered_by=self.clerk, **complete_24m())
        with self.assertRaises(services.LedgerError) as ctx:
            services.submit(record, by=staff("clerk2", ENTRY))
        self.assertEqual(ctx.exception.code, "NOT_AUTHOR")

    def test_evidence_is_required(self):
        values = complete_24m()
        values.update(evidence_reference="", evidence_note="")
        record = services.create_draft(self.line, entered_by=self.clerk, **values)
        with self.assertRaises(services.LedgerError) as ctx:
            services.submit(record, by=self.clerk)
        self.assertIn("evidence reference is required", ctx.exception.message)

    def test_inconsistent_values_are_refused(self):
        cases = [
            dict(term="30D", billing_period="30_days", contract_start=date(2026, 1, 1)),
            dict(term="30D", billing_period="month"),
            dict(contract_end=date(2025, 1, 1)),
            dict(discount_kind="coupon"),  # no amount / scope
            dict(discount_amount=Decimal("2.00")),  # amount without a kind
            dict(recurring_price=Decimal("-1.00")),
        ]
        for overrides in cases:
            with self.subTest(overrides=overrides):
                record = services.create_draft(self.line, entered_by=self.clerk, **complete_24m(**overrides))
                with self.assertRaises(services.LedgerError):
                    services.submit(record, by=self.clerk)

    def test_reject_needs_a_reason(self):
        record = services.create_draft(self.line, entered_by=self.clerk, **complete_24m())
        services.submit(record, by=self.clerk)
        with self.assertRaises(services.LedgerError):
            services.reject(record, reviewer=self.reviewer, note="")
        record = services.reject(record, reviewer=self.reviewer, note="Invoice is for another line.")
        self.assertEqual(record.state, Record.State.REJECTED)
        self.assertIsNone(services.current(self.line))

    def test_correction_supersedes_previous_version(self):
        first = self.verified()
        draft = services.draft_from_current(self.line, entered_by=self.clerk)
        self.assertEqual((draft.version, draft.recurring_price), (2, Decimal("12.14")))  # copied, then corrected
        draft.recurring_price = Decimal("11.50")
        draft.evidence_reference, draft.evidence_note = "INV-2002", "Price corrected per credit note."
        draft.save()
        services.submit(draft, by=self.clerk)
        services.approve(draft, reviewer=self.reviewer)
        first.refresh_from_db()
        self.assertEqual((first.state, first.superseded_by), (Record.State.SUPERSEDED, draft))
        self.assertEqual(services.current(self.line).recurring_price, Decimal("11.50"))


class ImmutabilityTests(LedgerTestCase):
    def test_commercial_fields_frozen_after_submission(self):
        record = services.create_draft(self.line, entered_by=self.clerk, **complete_24m())
        record.recurring_price = Decimal("13.00")
        record.save()  # still a draft: fine
        services.submit(record, by=self.clerk)
        record.refresh_from_db()
        record.recurring_price = Decimal("1.00")
        with self.assertRaises(ImmutableRecord):
            record.save()
        record.refresh_from_db()
        record.review_note = "Looking at it"  # workflow field: allowed
        record.save()

    def test_only_drafts_can_be_deleted(self):
        record = self.verified()
        with self.assertRaises(ImmutableRecord):
            record.delete()
        draft = services.create_draft(self.line, entered_by=self.clerk, **complete_24m())
        draft.delete()

    def test_one_verified_record_per_line(self):
        self.verified()
        with self.assertRaises(IntegrityError), transaction.atomic():
            Record.objects.create(line=self.line, version=9, state=Record.State.VERIFIED)


class StatusTests(LedgerTestCase):
    def test_no_record_means_contact_support(self):
        result = services.status(self.line)
        self.assertFalse(result.available)
        self.assertEqual(result.reason_code, "NO_VERIFIED_RECORD")
        self.assertIn("contact our support team", result.customer_message)

    def test_complete_24_month_record_is_available(self):
        self.verified()
        result = services.status(self.line)
        self.assertTrue(result.available)
        self.assertEqual(result.customer_message, "")

    def test_missing_dates_are_reported_never_guessed(self):
        self.verified(**complete_24m(contract_start=None, contract_end=None, next_renewal_date=None))
        result = services.status(self.line)
        self.assertEqual(result.reason_code, "INCOMPLETE_RECORD")
        self.assertEqual(set(result.missing), {"contract_start", "contract_end", "next_renewal_date"})

    def test_30_day_line_needs_its_real_renewal_date(self):
        self.verified(**complete_24m(term="30D", billing_period="30_days", contract_start=None,
                                     contract_end=None, next_renewal_date=None))
        self.assertEqual(services.status(self.line).missing, ["next_renewal_date"])


class SeedingTests(LedgerTestCase):
    def new_line(self):
        return Line.objects.create(owner=self.customer, plan=self.plan, term="12M")

    def test_line_created_signal_seeds_a_verified_snapshot(self):
        line = self.new_line()
        order = self.order(line, promo={"code": "WELCOME", "discount": "2.00"})
        signals.send(signals.line_created, sender=AddLineOrder, order=order, line=line)

        record = services.current(line)
        self.assertEqual((record.source, record.source_reference, record.version),
                         (Record.Source.ADD_LINE_ORDER, order.order_reference, 1))
        self.assertEqual((record.recurring_price, record.list_price, record.term, record.billing_period),
                         (Decimal("9.99"), Decimal("9.99"), "12M", "month"))
        self.assertEqual((record.vat_rate_percent, record.prices_include_vat), (Decimal("20.00"), True))
        self.assertEqual((record.discount_kind, record.discount_scope, record.discount_amount),
                         ("coupon", "first_payment", Decimal("2.00")))
        # Not in the order, so not filled in (the quote's first_renewal_date is only a disclosure).
        self.assertIsNone(record.contract_start)
        self.assertIsNone(record.next_renewal_date)
        self.assertIsNone(record.entered_by)
        status = services.status(line)
        self.assertFalse(status.available)
        self.assertIn("next_renewal_date", status.missing)

    def test_seeding_is_idempotent(self):
        line = self.new_line()
        order = self.order(line)
        services.seed_from_add_line_order(order)
        services.seed_from_add_line_order(order)
        self.assertEqual(Record.objects.filter(line=line).count(), 1)

    def test_unpaid_order_is_not_seeded(self):
        line = self.new_line()
        self.assertIsNone(services.seed_from_add_line_order(self.order(line, paid=False)))
        self.assertFalse(Record.objects.exists())

    def test_never_overrides_existing_finance_records(self):
        self.verified()
        self.assertIsNone(services.seed_from_add_line_order(self.order(self.line)))
        self.assertEqual(Record.objects.filter(line=self.line).count(), 1)

    def test_bad_quote_is_skipped_not_raised(self):
        line = self.new_line()
        order = self.order(line)
        order.quote = {"term": "12M"}
        order.save()
        self.assertIsNone(services.seed_from_add_line_order(order))

    def test_backfill_command(self):
        lines = [self.new_line(), self.new_line()]
        for line in lines:
            self.order(line)
        out = StringIO()
        call_command("seed_line_ledger", "--dry-run", stdout=out)
        self.assertIn("Would seed 2", out.getvalue())
        self.assertFalse(Record.objects.exists())
        call_command("seed_line_ledger", stdout=StringIO())
        self.assertEqual(Record.objects.filter(state="verified").count(), 2)
        out = StringIO()
        call_command("seed_line_ledger", stdout=out)  # second run: nothing left
        self.assertIn("Seeded 0", out.getvalue())


class AdminTests(LedgerTestCase):
    def test_reviewer_approves_through_admin_and_author_cannot(self):
        record = services.create_draft(self.line, entered_by=self.clerk, **complete_24m())
        services.submit(record, by=self.clerk)
        url = "/admin/line_ledger/linecommercialrecord/"

        self.client.force_login(self.clerk)
        self.client.post(url, {"action": "approve_records", "_selected_action": [record.pk]})
        record.refresh_from_db()
        self.assertEqual(record.state, Record.State.PENDING_REVIEW)  # entry role can't approve

        self.client.force_login(self.reviewer)
        self.assertEqual(self.client.get(url).status_code, 200)
        self.client.post(url, {"action": "approve_records", "_selected_action": [record.pk]})
        record.refresh_from_db()
        self.assertEqual(record.state, Record.State.VERIFIED)

    def test_finance_entry_adds_a_draft_through_admin(self):
        self.client.force_login(self.clerk)
        response = self.client.post("/admin/line_ledger/linecommercialrecord/add/", {
            "line": self.line.pk, "source_reference": "TICKET-9", "evidence_reference": "INV-9",
            "evidence_note": "Checked.", "term": "24M", "billing_period": "month", "currency": "GBP",
            "recurring_price": "12.14", "discount_kind": "none", "prices_include_vat": "true",
        })
        self.assertEqual(response.status_code, 302)
        record = Record.objects.get()
        self.assertEqual((record.state, record.entered_by, record.version), ("draft", self.clerk, 1))


class RoleTests(TestCase):
    def test_roles_exist_with_separate_permissions(self):
        entry = Group.objects.get(name=ENTRY).permissions.values_list("codename", flat=True)
        review = Group.objects.get(name=REVIEWER).permissions.values_list("codename", flat=True)
        self.assertIn("enter_commercial_record", entry)
        self.assertNotIn("review_commercial_record", entry)
        self.assertIn("review_commercial_record", review)
        self.assertNotIn("enter_commercial_record", review)


class FulfilmentHookTests(LedgerTestCase):
    def test_add_line_fulfilment_seeds_the_ledger(self):
        # The real hook: add_line fulfilment sends line_created when it creates the line.
        from apps.add_line.services import fulfilment
        from apps.sims.models import Sim

        order = self.order(None)
        sim = Sim.objects.create(iccid="8944000000000000777", serial_number="SER777", msisdn="447700900777")
        line = fulfilment._ensure_line(order, sim)
        record = services.current(line)
        self.assertEqual((record.source_reference, record.recurring_price),
                         (order.order_reference, Decimal("9.99")))
        self.assertEqual(record.effective_from, timezone.localdate(order.paid_at))
