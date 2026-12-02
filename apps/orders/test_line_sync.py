"""Website checkout → Line (Change plan CTO Addendum V1.1 §01, gates 01–03).

Transatel is always faked: activation via the patched `apps.sims.fulfilment.get_service`
(from test_sim_fulfilment.Base) and the read-back via `apps.sims.transatel.get_service`.
"""

from decimal import Decimal
from io import StringIO
from unittest import mock

from django.contrib.auth import get_user_model
from django.core import mail
from django.core.management import call_command
from django.test import override_settings

from apps.add_line.models import Line, LineEvent
from apps.line_ledger.models import LineCommercialRecord as Record
from apps.orders import line_sync
from apps.orders.test_sim_fulfilment import Base, FakeTransatel, add_stock, paid_payment, plan_line
from apps.plans.models import Plan
from apps.sims.models import Order, Sim
from apps.sims.transatel.exceptions import TransatelAPIError

User = get_user_model()
SYNC = override_settings(MAIN_CHECKOUT_LINE_SYNC_ENABLED=True, MAIN_CHECKOUT_LINE_SYNC_SINCE="2026-01-01")


class Network(FakeTransatel):
    """Fake supplier with a subscriber read whose status the test controls."""

    def __init__(self, status="Active", read_error=None):
        super().__init__()
        self.status = status
        self.read_error = read_error
        self.reads = 0

    def get_subscriber_by_serial(self, serial):
        self.reads += 1
        if self.read_error:
            raise self.read_error
        return {"status": self.status, "msisdn": "447700900111"}


def priced_line(quantity=1, duration=730, price="16.99", list_price="16.99", programme=None):
    return {**plan_line(quantity=quantity), "duration": duration, "price": float(Decimal(price)),
            "list_price": float(Decimal(list_price)), "discount_programme": programme}


class LineSyncBase(Base):
    def setUp(self):
        super().setUp()
        self.transatel = Network()
        read = mock.patch("apps.sims.transatel.get_service", side_effect=lambda: self.transatel)
        read.start()
        self.addCleanup(read.stop)
        self.buyer = User.objects.create_user("buyer", "buyer@example.com", "pw")
        self.plan = Plan.objects.create(id=24, name="Zoiko Standard 10GB", price=Decimal("14.99"),
                                        price_24=Decimal("16.99"), duration_days=30, transatelID="TSL_UK_DATA_10GB")
        add_stock(3)

    def buy(self, cart=None, user="buyer", **extra):
        payment = paid_payment(cart=cart or [priced_line()], user=self.buyer if user == "buyer" else user, **extra)
        return self.process(payment)

    def lines(self):
        return Line.objects.filter(source=Line.Source.MAIN_CHECKOUT)


class SwitchTests(LineSyncBase):
    def test_off_by_default(self):
        payment = self.buy()
        self.assertEqual(payment.sim_status, "done")
        self.assertFalse(self.lines().exists())

    @override_settings(MAIN_CHECKOUT_LINE_SYNC_ENABLED=True, MAIN_CHECKOUT_LINE_SYNC_SINCE="")
    def test_needs_a_start_date(self):
        self.buy()
        self.assertFalse(self.lines().exists())

    @override_settings(MAIN_CHECKOUT_LINE_SYNC_ENABLED=True, MAIN_CHECKOUT_LINE_SYNC_SINCE="2099-01-01")
    def test_historical_orders_are_never_linked(self):
        self.buy()
        self.assertFalse(self.lines().exists())
        call_command("sync_checkout_lines", stdout=StringIO())
        self.assertFalse(self.lines().exists())

    @SYNC
    def test_canary_list(self):
        with override_settings(MAIN_CHECKOUT_LINE_SYNC_USER_IDS="999999"):
            self.buy()
        self.assertFalse(self.lines().exists())
        with override_settings(MAIN_CHECKOUT_LINE_SYNC_USER_IDS=str(self.buyer.pk)):
            call_command("sync_checkout_lines", stdout=StringIO())
        self.assertEqual(self.lines().count(), 1)


@SYNC
class ExactlyOneLineTests(LineSyncBase):
    """Gate 01."""

    def test_logged_in_buyer_gets_one_owned_active_line(self):
        payment = self.buy()
        line = self.lines().get()
        sim = Sim.objects.get(order_reference=payment.order_ref)
        self.assertEqual((line.owner, line.sim, line.source_reference), (self.buyer, sim, payment.order_ref))
        self.assertEqual((line.plan, line.term), (self.plan, "24M"))
        self.assertEqual(line.status, Line.Status.ACTIVE)  # confirmed by the subscriber read
        self.assertIsNotNone(line.activated_at)

    def test_retries_and_repeated_runs_never_duplicate(self):
        payment = self.buy()
        line_sync.after_fulfilment(payment.pk)
        line_sync.sync_payment(payment)
        call_command("sync_checkout_lines", stdout=StringIO())
        call_command("sync_checkout_lines", stdout=StringIO())
        self.assertEqual(self.lines().count(), 1)

    def test_one_line_per_sim_for_multi_sim_orders(self):
        self.buy(cart=[priced_line(quantity=2)])
        self.assertEqual(self.lines().count(), 2)
        self.assertEqual(self.lines().values("sim").distinct().count(), 2)

    def test_add_a_number_line_for_the_same_sim_is_not_duplicated(self):
        payment = paid_payment(cart=[priced_line()], user=self.buyer)
        with override_settings(MAIN_CHECKOUT_LINE_SYNC_ENABLED=False):
            payment = self.process(payment)
        sim = Sim.objects.get(order_reference=payment.order_ref)
        Line.objects.create(owner=self.buyer, sim=sim, status=Line.Status.ACTIVE)  # e.g. claimed already
        result = line_sync.sync_payment(payment)
        self.assertEqual((len(result.created), result.already_linked), (0, 1))
        self.assertEqual(Line.objects.filter(sim=sim).count(), 1)

    def test_creating_a_line_makes_no_supplier_change(self):
        self.buy()
        activations = len(self.transatel.activations)
        call_command("sync_checkout_lines", stdout=StringIO())
        self.assertEqual(len(self.transatel.activations), activations)  # only reads, never activate/modify


@SYNC
class ActivationReadBackTests(LineSyncBase):
    """Gate 02: payment without supplier activation never makes an ACTIVE line."""

    def test_not_live_yet_stays_pending_then_reconciles(self):
        self.transatel.status = "Available"
        self.buy()
        line = self.lines().get()
        self.assertEqual(line.status, Line.Status.PENDING_ACTIVATION)
        self.transatel.status = "Active"
        call_command("sync_checkout_lines", stdout=StringIO())
        line.refresh_from_db()
        self.assertEqual(line.status, Line.Status.ACTIVE)

    def test_supplier_read_failure_leaves_it_pending(self):
        self.transatel.read_error = TransatelAPIError("down", status_code=503)
        self.buy()
        self.assertEqual(self.lines().get().status, Line.Status.PENDING_ACTIVATION)

    def test_failed_activation_creates_no_line(self):
        self.transatel.fail = TransatelAPIError("rejected", status_code=400)
        payment = self.buy()
        self.assertEqual(payment.sim_status, "failed")
        self.assertFalse(self.lines().exists())


@SYNC
class OwnershipTests(LineSyncBase):
    """Gate 03: guest, mismatched and other-account SIMs never appear under another account."""

    def test_guest_checkout_gets_no_line(self):
        self.buy(user=None)
        self.assertFalse(self.lines().exists())

    def test_email_match_alone_never_links(self):
        # A guest order with the account holder's email is still a guest order.
        self.buy(user=None, email=self.buyer.email)
        self.assertFalse(Line.objects.filter(owner=self.buyer).exists())

    def test_sim_order_for_another_account_is_a_conflict(self):
        payment = paid_payment(cart=[priced_line()], user=self.buyer)
        with override_settings(MAIN_CHECKOUT_LINE_SYNC_ENABLED=False):
            payment = self.process(payment)
        Order.objects.filter(order_reference=payment.order_ref).update(user_id="424242")
        mail.outbox.clear()
        with self.captureOnCommitCallbacks(execute=True):
            result = line_sync.sync_payment(payment)
        self.assertEqual((len(result.created), len(result.conflicts)), (0, 1))
        self.assertFalse(self.lines().exists())
        self.assertTrue(LineEvent.objects.filter(kind="checkout_line_conflict").exists())
        self.assertEqual(len(mail.outbox), 1)
        line_sync.sync_payment(payment)  # recorded and alerted once only
        self.assertEqual(LineEvent.objects.filter(kind="checkout_line_conflict").count(), 1)

    def test_sim_on_another_accounts_line_is_never_moved(self):
        payment = paid_payment(cart=[priced_line()], user=self.buyer)
        with override_settings(MAIN_CHECKOUT_LINE_SYNC_ENABLED=False):
            payment = self.process(payment)
        sim = Sim.objects.get(order_reference=payment.order_ref)
        other = User.objects.create_user("someone-else")
        Line.objects.create(owner=other, sim=sim, status=Line.Status.ACTIVE)
        result = line_sync.sync_payment(payment)
        self.assertEqual(len(result.conflicts), 1)
        self.assertEqual(Line.objects.get(sim=sim).owner, other)


@SYNC
class LedgerTests(LineSyncBase):
    def test_plain_price_line_is_seeded_without_invented_dates(self):
        payment = self.buy()
        record = Record.objects.get(line=self.lines().get())
        self.assertEqual((record.source, record.source_reference), ("main_checkout", payment.order_ref))
        self.assertEqual((record.recurring_price, record.term, record.billing_period),
                         (Decimal("16.99"), "24M", "month"))
        self.assertIsNone(record.next_renewal_date)
        self.assertIsNone(record.contract_start)
        self.assertIsNone(record.vat_rate_percent)

    def test_discounted_or_couponed_lines_are_left_for_finance(self):
        self.buy(cart=[priced_line(price="11.89", programme="public_sector")])
        self.assertFalse(Record.objects.exists())
        payment = paid_payment(cart=[priced_line()], user=self.buyer)
        payment.payload["totals"] = {"total": "14.99", "discount": "2.00"}
        payment.save()
        self.process(payment)
        self.assertFalse(Record.objects.exists())

    def test_unknown_duration_leaves_term_and_ledger_empty(self):
        self.buy(cart=[{**priced_line(), "duration": None}])
        line = self.lines().get()
        self.assertEqual(line.term, "")
        self.assertFalse(Record.objects.exists())


@SYNC
class CommandTests(LineSyncBase):
    def test_repairs_a_missed_sync_and_dry_run_writes_nothing(self):
        payment = paid_payment(cart=[priced_line()], user=self.buyer)
        with override_settings(MAIN_CHECKOUT_LINE_SYNC_ENABLED=False):
            self.process(payment)  # sync was off when it was fulfilled
        out = StringIO()
        call_command("sync_checkout_lines", "--dry-run", stdout=out)
        self.assertIn(payment.order_ref, out.getvalue())
        self.assertFalse(self.lines().exists())
        out = StringIO()
        call_command("sync_checkout_lines", stdout=out)
        self.assertIn("1 line(s) created", out.getvalue())
        self.assertEqual(self.lines().get().status, Line.Status.ACTIVE)
