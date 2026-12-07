"""Read-only historical orders report (Change plan CTO Addendum V1.1 §02)."""

import io
import os
import tempfile
from decimal import Decimal
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase

from apps.add_line.models import Line, LineClaim, LineEvent
from apps.orders import reconciliation
from apps.orders.models import CheckoutPayment
from apps.orders.test_sim_fulfilment import paid_payment
from apps.plans.models import Plan
from apps.sims.models import Order, Sim

User = get_user_model()


def cart_line(duration=730, programme=None):
    return {"type": "plan", "plan_id": 24, "id": 24, "title": "Standard", "quantity": 1, "duration": duration,
            "price": 16.99, "list_price": 16.99, "discount_programme": programme, "simTypeKey": "esim",
            "simType": "eSIM", "transatelID": "TSL_10GB"}


class ReportTests(TestCase):
    def setUp(self):
        self.alice = User.objects.create_user("alice", "alice@example.com", "pw")
        self.bob = User.objects.create_user("bob", "bob@example.com", "pw")
        Plan.objects.create(id=24, name="Standard", price=Decimal("16.99"), duration_days=30, transatelID="TSL_10GB")
        self.n = 0

    def sim(self, ref, inventory=Sim.Inventory.ACTIVATED):
        self.n += 1
        return Sim.objects.create(iccid=f"894400000000000{self.n:04d}", serial_number=f"SN{self.n}",
                                  msisdn=f"44770090{self.n:04d}", type_of_sim="eUICC", order_reference=ref,
                                  inventory=inventory, activation_transaction_id="TX" if inventory == "ACTIVATED" else "")

    def checkout(self, user, cart=None, with_sim=True, inventory=Sim.Inventory.ACTIVATED, coupon="0.00"):
        payment = paid_payment(cart=cart or [cart_line()], user=user, sim_status="done")
        payment.payload["totals"] = {"total": "16.99", "discount": coupon}
        payment.save()
        sim = None
        if with_sim:
            sim = self.sim(payment.order_ref, inventory)
            Order.objects.create(order_reference=payment.order_ref, user_id=str(user.pk) if user else "",
                                 assigned=[{"iccid": sim.iccid, "transatelID": "TSL_10GB",
                                            "cart_key": f"{payment.order_ref}-1"}])
        return payment, sim

    def row(self, report, ref):
        return next(r for r in report.rows if r["order_reference"] == ref)

    def test_categories(self):
        candidate, _ = self.checkout(self.alice)
        guest, _ = self.checkout(None)
        linked, linked_sim = self.checkout(self.alice)
        Line.objects.create(owner=self.alice, sim=linked_sim, status=Line.Status.ACTIVE)
        conflict, conflict_sim = self.checkout(self.alice)
        Line.objects.create(owner=self.bob, sim=conflict_sim, status=Line.Status.ACTIVE)
        no_sim, _ = self.checkout(self.alice, with_sim=False)
        reserved, _ = self.checkout(self.alice, inventory=Sim.Inventory.RESERVED)
        api_sim = self.sim("ZK-1700000000")
        Order.objects.create(order_reference="ZK-1700000000", user_id=str(self.alice.pk),
                             assigned=[{"iccid": api_sim.iccid}])
        self.sim("WC-1042")  # activated, no order rows at all

        report = reconciliation.build()
        expected = {
            candidate.order_ref: "CANDIDATE_VERIFIED_OWNER", guest.order_ref: "GUEST_OR_UNVERIFIED",
            linked.order_ref: "ALREADY_LINKED", conflict.order_ref: "CONFLICT", no_sim.order_ref: "NOT_ACTIVATED",
            reserved.order_ref: "NOT_ACTIVATED",
            # The old open endpoint's user_id came from the request body: never treated as an owner.
            "ZK-1700000000": "GUEST_OR_UNVERIFIED", "WC-1042": "NO_ORDER_RECORD",
        }
        for ref, category in expected.items():
            with self.subTest(ref=ref):
                self.assertEqual(self.row(report, ref)["category"], category)
        self.assertEqual(self.row(report, no_sim.order_ref)["row_type"], "order_without_sim")
        self.assertEqual(self.row(report, "ZK-1700000000")["order_source"], "sim_order_api")
        self.assertEqual(report.rows[0]["category"], "CONFLICT")  # worst first

    def test_ownership_classes(self):
        """Five-line limit, CTO V1.4 §05: verified, unclaimed guest, conflicted or missing evidence."""
        candidate, _ = self.checkout(self.alice)
        guest, _ = self.checkout(None)
        guest_no_sim, _ = self.checkout(None, with_sim=False)
        claimed_guest, claimed_sim = self.checkout(None)  # later attached through a verified claim
        Line.objects.create(owner=self.bob, sim=claimed_sim, status=Line.Status.ACTIVE,
                            source=Line.Source.LEGACY_CLAIM)
        conflict, conflict_sim = self.checkout(self.alice)
        Line.objects.create(owner=self.bob, sim=conflict_sim, status=Line.Status.ACTIVE)
        no_sim, _ = self.checkout(self.alice, with_sim=False)
        api_sim = self.sim("ZK-1700000000")
        Order.objects.create(order_reference="ZK-1700000000", user_id=str(self.alice.pk),
                             assigned=[{"iccid": api_sim.iccid}])
        self.sim("WC-1042")  # activated, no order rows at all

        report = reconciliation.build()
        expected = {
            candidate.order_ref: reconciliation.VERIFIED_ACCOUNT_OWNED,
            no_sim.order_ref: reconciliation.VERIFIED_ACCOUNT_OWNED,
            claimed_guest.order_ref: reconciliation.VERIFIED_ACCOUNT_OWNED,
            guest.order_ref: reconciliation.UNCLAIMED_GUEST,
            guest_no_sim.order_ref: reconciliation.UNCLAIMED_GUEST,
            conflict.order_ref: reconciliation.CONFLICTED,
            # user_id text from the old open endpoint is not evidence of an owner.
            "ZK-1700000000": reconciliation.MISSING_EVIDENCE,
            "WC-1042": reconciliation.MISSING_EVIDENCE,
        }
        for ref, ownership in expected.items():
            with self.subTest(ref=ref):
                self.assertEqual(self.row(report, ref)["ownership_class"], ownership)
        self.assertEqual(report.by_ownership[reconciliation.MISSING_EVIDENCE], 2)
        self.assertEqual(set(report.by_ownership) - set(reconciliation.OWNERSHIP_CLASSES), set())

    def test_duplicates_and_user_id_mismatch_are_conflicts(self):
        payment, sim = self.checkout(self.alice)
        Order.objects.create(order_reference="ZK-OTHER", assigned=[{"iccid": sim.iccid}])
        row = self.row(reconciliation.build(), payment.order_ref)
        self.assertEqual(row["category"], "CONFLICT")
        self.assertIn("listed in 2 orders", row["reasons"])

        mismatch, _ = self.checkout(self.alice)
        Order.objects.filter(order_reference=mismatch.order_ref).update(user_id=str(self.bob.pk))
        row = self.row(reconciliation.build(), mismatch.order_ref)
        self.assertEqual((row["category"], row["user_ids_agree"]), ("CONFLICT", "no"))

    def test_claim_by_another_account_is_a_conflict(self):
        payment, sim = self.checkout(self.alice)
        LineClaim.objects.create(owner=self.bob, matched_sim=sim, status=LineClaim.Status.APPROVED)
        self.assertEqual(self.row(reconciliation.build(), payment.order_ref)["category"], "CONFLICT")

    def test_commercial_gaps(self):
        plain, _ = self.checkout(self.alice)
        discounted, _ = self.checkout(self.alice, cart=[cart_line(programme="public_sector")])
        couponed, _ = self.checkout(self.alice, coupon="2.00")
        unknown_term, _ = self.checkout(self.alice, cart=[cart_line(duration=None)])
        report = reconciliation.build()
        row = self.row(report, plain.order_ref)
        self.assertEqual((row["term"], row["unit_price"]), ("24M", 16.99))
        self.assertEqual(row["commercial_gaps"], "contract_dates_unverified; renewal_date_unverified")
        self.assertIn("discount_recurrence_unknown", self.row(report, discounted.order_ref)["commercial_gaps"])
        self.assertIn("coupon_allocation_unknown", self.row(report, couponed.order_ref)["commercial_gaps"])
        self.assertIn("term_unknown", self.row(report, unknown_term.order_ref)["commercial_gaps"])

    def test_never_writes_and_never_calls_the_supplier_unless_asked(self):
        self.checkout(self.alice)
        self.checkout(None)
        counts = lambda: (Line.objects.count(), LineEvent.objects.count(), CheckoutPayment.objects.count(),  # noqa: E731
                          Sim.objects.count(), Order.objects.count())
        before = counts()
        with mock.patch("apps.sims.transatel.get_service", side_effect=AssertionError("no supplier call")):
            reconciliation.build()
        self.assertEqual(counts(), before)

    def test_optional_read_only_supplier_check(self):
        payment, _ = self.checkout(self.alice)
        service = mock.Mock()
        service.get_subscriber_by_serial.return_value = {"status": "Active"}
        with mock.patch("apps.sims.transatel.get_service", return_value=service):
            report = reconciliation.build(check_supplier=True, supplier_limit=5)
        self.assertEqual(self.row(report, payment.order_ref)["supplier_status"], "Active")
        service.activate_order_sim.assert_not_called()
        service.modify_subscriber_add_package.assert_not_called()

    def test_output_has_no_emails_and_masked_identifiers(self):
        payment, sim = self.checkout(self.alice)
        buffer = io.StringIO()
        reconciliation.build().write_csv(buffer)
        text = buffer.getvalue()
        self.assertNotIn("@", text)
        self.assertNotIn(sim.iccid, text)
        self.assertNotIn(sim.msisdn, text)
        self.assertIn(sim.iccid[-4:], text)

    def test_date_window(self):
        payment, _ = self.checkout(self.alice)
        report = reconciliation.build(since="2099-01-01")
        self.assertFalse(any(r["order_reference"] == payment.order_ref for r in report.rows))

    def test_command_writes_csv_and_summary(self):
        self.checkout(self.alice)
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "report.csv")
            out = io.StringIO()
            call_command("checkout_line_report", "--out", path, stdout=out)
            with open(path, encoding="utf-8") as handle:
                content = handle.read()
        self.assertIn("CANDIDATE_VERIFIED_OWNER", content)
        self.assertIn("CANDIDATE_VERIFIED_OWNER", out.getvalue())
        self.assertIn("ownership_class", content.splitlines()[0])
        self.assertIn("VERIFIED_ACCOUNT_OWNED", out.getvalue())
        self.assertIn("MISSING_EVIDENCE", out.getvalue())
        self.assertIn("Nothing in the database was changed", out.getvalue())
