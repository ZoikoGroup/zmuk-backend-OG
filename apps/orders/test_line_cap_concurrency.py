"""Five-line limit under real concurrency (CTO Addendum V1.4, gate G2).

These tests start several database connections at the same moment (threads
held at a barrier) and check that the account lock in
apps/add_line/services/capacity.py and the order lock in
apps/orders/slot_release.py / sim_fulfilment._claim really serialise them:

  * many checkouts for one account can never reserve more than five lines;
  * a multi-SIM basket is taken whole or not at all, even in a race;
  * website checkout, Add a New Number and SIM claims share the same limit;
  * two paid orders re-checked at the same time can't both take the last slot;
  * the two-person refund release and SIM activation can never both win.

They need PostgreSQL (row locks, one connection per thread) and are skipped
on SQLite, which serialises every write anyway. Run with a Postgres
DATABASE_URL, e.g.:

    python manage.py test apps.orders.test_line_cap_concurrency
"""

import threading
import time
from unittest import mock, skipUnless

from django.contrib.auth.models import Group, User
from django.db import close_old_connections, connection, connections, transaction
from django.test import TransactionTestCase, override_settings

from apps.add_line.models import CapacityHold, Line
from apps.add_line.services import capacity
from apps.orders import line_cap, sim_fulfilment, slot_release
from apps.orders.models import CheckoutPayment, LineSlotRelease
from apps.orders.test_sim_fulfilment import paid_payment, plan_line, stripe_intent_for

ROUNDS = 5


def race(*jobs):
    """Run every job in its own thread and database connection, all released
    at the same instant. Returns each job's result (or the exception it raised)."""
    barrier = threading.Barrier(len(jobs))
    results = [None] * len(jobs)

    def run(i, job):
        try:
            close_old_connections()
            connection.ensure_connection()  # connect before the start line
            barrier.wait(timeout=30)
            results[i] = job()
        except Exception as exc:  # recorded, checked by the test
            results[i] = exc
        finally:
            connections.close_all()

    threads = [threading.Thread(target=run, args=(i, job)) for i, job in enumerate(jobs)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert not any(t.is_alive() for t in threads), "a thread did not finish (deadlock?)"
    return results


@skipUnless(connection.vendor == "postgresql", "needs PostgreSQL (row locks across connections)")
@override_settings(MAX_CONSUMER_LINES=5, MAIN_CHECKOUT_LINE_CAP_ENABLED=True, MAIN_CHECKOUT_LINE_CAP_USER_IDS="")
class LineCapConcurrencyTests(TransactionTestCase):
    serialized_rollback = False

    def setUp(self):
        self.buyer = User.objects.create_user("buyer", "buyer@example.com", "pw")

    def fresh_buyer(self, n):
        return User.objects.create_user(f"buyer{n}", f"buyer{n}@example.com", "pw")

    def used(self, user):
        return capacity.get_usage(user).used

    def errors(self, results):
        """Fail on anything other than a success or a capacity refusal."""
        unexpected = [r for r in results if isinstance(r, Exception)
                      and not isinstance(r, (capacity.CapacityExceeded, line_cap.LineLimitExceeded))]
        self.assertEqual(unexpected, [])

    # ── website checkout ──

    def test_ten_simultaneous_checkouts_reserve_exactly_five(self):
        for n in range(ROUNDS):
            user = self.fresh_buyer(n)
            results = race(*[
                (lambda i=i: capacity.reserve_for_checkout(user, 1, f"CHK-R{n}-{i}")) for i in range(10)
            ])
            self.errors(results)
            won = [r for r in results if not isinstance(r, Exception)]
            self.assertEqual(len(won), 5, f"round {n}")
            self.assertEqual(self.used(user), 5)

    def test_checkout_through_line_cap_reserve(self):
        """The same race through the checkout entry point (line_cap.reserve)."""
        basket = [plan_line(quantity=1)]
        results = race(*[(lambda i=i: line_cap.reserve(self.buyer, basket, f"CHK-L{i}")) for i in range(8)])
        self.errors(results)
        self.assertEqual(sum(1 for r in results if r == 1), 5)
        self.assertEqual(self.used(self.buyer), 5)

    def test_multi_sim_baskets_are_whole_or_nothing(self):
        for n in range(ROUNDS):
            user = self.fresh_buyer(n)
            Line.objects.create(owner=user, status=Line.Status.ACTIVE)  # 4 free
            results = race(*[
                (lambda i=i: capacity.reserve_for_checkout(user, 3, f"CHK-M{n}-{i}")) for i in range(4)
            ])
            self.errors(results)
            self.assertEqual(sum(1 for r in results if not isinstance(r, Exception)), 1, f"round {n}")
            self.assertEqual(self.used(user), 4)
            for ref_holds in (CapacityHold.objects.filter(owner=user, checkout_reference=f"CHK-M{n}-{i}",
                                                          status=CapacityHold.Status.HELD).count()
                              for i in range(4)):
                self.assertIn(ref_holds, (0, 3))  # never a partial basket

    # ── every route shares the limit ──

    def test_checkout_add_a_number_and_claims_share_the_limit(self):
        def claim():
            with transaction.atomic():
                hold = capacity.slot_for_new_line(self.buyer)
                line = Line.objects.create(owner=self.buyer, status=Line.Status.ACTIVE,
                                           source=Line.Source.LEGACY_CLAIM)
                if hold is not None:
                    capacity.consume_hold(hold, line)
                return line

        jobs = [(lambda i=i: capacity.reserve_for_checkout(self.buyer, 2, f"CHK-X{i}")) for i in range(3)]
        jobs += [(lambda: capacity.acquire_hold(self.buyer)) for _ in range(3)]
        jobs += [claim for _ in range(3)]
        results = race(*jobs)
        self.errors(results)
        self.assertLessEqual(self.used(self.buyer), 5)
        self.assertGreaterEqual(self.used(self.buyer), 4)  # something got in; at most one slot left over

    # ── after payment ──

    def test_two_paid_orders_cannot_both_take_the_last_slot(self):
        for n in range(ROUNDS):
            user = self.fresh_buyer(n)
            for _ in range(4):
                Line.objects.create(owner=user, status=Line.Status.ACTIVE)
            # Both checkouts' slots lapsed before payment; one slot is free.
            results = race(*[
                (lambda i=i: capacity.secure_paid_checkout(user, 1, f"CHK-P{n}-{i}")) for i in range(2)
            ])
            self.errors(results)
            self.assertEqual(sum(1 for r in results if r is None), 1, f"round {n}")
            self.assertEqual(self.used(user), 5)


@skipUnless(connection.vendor == "postgresql", "needs PostgreSQL (row locks across connections)")
@override_settings(MAX_CONSUMER_LINES=5, STRIPE_SECRET_KEY="sk_test_dummy")
class ReleaseVersusActivationTests(TransactionTestCase):
    """Race safety (§04): the refund release and SIM activation lock the same
    order row, so exactly one of them wins — never both."""

    def setUp(self):
        self.buyer = User.objects.create_user("buyer", "buyer@example.com", "pw")
        self.finance = self.staff("fin", "Line slot release: Finance")
        self.ops = self.staff("ops", "Line slot release: Operations")
        self.refunds = {}
        for target, effect in (("retrieve_intent", stripe_intent_for), ("retrieve_refund", self.refunds.get)):
            patcher = mock.patch(f"apps.orders.payment_verification.{target}", side_effect=effect)
            patcher.start()
            self.addCleanup(patcher.stop)

    def staff(self, name, group):
        user = User.objects.create_user(name, f"{name}@zoiko.test", "pw", is_staff=True)
        user.groups.add(Group.objects.get(name=group))
        return User.objects.get(pk=user.pk)

    def held_order(self, n):
        # Paid and waiting (supplier switch off): both activation and release are allowed to start.
        buyer = User.objects.create_user(f"buyer{n}", f"buyer{n}@example.com", "pw")
        payment = paid_payment(user=buyer, cart=[plan_line()], sim_status=CheckoutPayment.SIM_HELD)
        capacity.reserve_for_checkout(buyer, 1, payment.order_ref)
        capacity.mark_checkout_paid(payment.order_ref)
        refund_id = f"re_{n}"
        self.refunds[refund_id] = {"id": refund_id, "payment_intent": payment.stripe_payment_intent_id,
                                   "status": "succeeded", "amount": payment.amount_pence,
                                   "currency": payment.currency, "charge": "ch_1"}
        return payment, slot_release.finance_verify(self.finance, payment.order_ref, refund_id)

    def test_exactly_one_of_release_and_activation_wins(self):
        """A third connection holds the order lock while both sides queue up
        behind it (arrival order alternating each round), then lets go: both
        contend at the lock, and both possible winners are exercised."""
        ok = slot_release.OperationsConfirmation(True, True, True, "AUR-1")
        winners = {"release": 0, "activation": 0}
        for n in range(ROUNDS * 2):
            payment, record = self.held_order(n)
            release_first = n % 2 == 0

            def hold_lock():
                with transaction.atomic():
                    CheckoutPayment.objects.select_for_update().get(pk=payment.pk)
                    time.sleep(1.0)  # both sides are now waiting for this row

            def release():
                time.sleep(0.1 if release_first else 0.4)
                return slot_release.operations_release(self.ops, record.pk, ok)

            def activate():
                time.sleep(0.4 if release_first else 0.1)
                return sim_fulfilment._claim(payment.pk)

            _, released, claimed = race(hold_lock, release, activate)
            payment.refresh_from_db()
            record.refresh_from_db()
            release_won = isinstance(released, LineSlotRelease)
            activation_won = isinstance(claimed, CheckoutPayment)
            self.assertNotEqual(release_won, activation_won, f"round {n}: {released!r} / {claimed!r}")
            if release_won:
                winners["release"] += 1
                self.assertEqual(payment.sim_status, CheckoutPayment.SIM_MANUAL)
                self.assertEqual(capacity.checkout_holds(payment.order_ref).count(), 0)
            else:
                winners["activation"] += 1
                self.assertIsInstance(released, slot_release.ReleaseRefused)
                self.assertEqual(released.code, "PROVISIONED")
                self.assertEqual(payment.sim_status, CheckoutPayment.SIM_PROCESSING)
                self.assertEqual(record.status, LineSlotRelease.Status.AWAITING_OPERATIONS)
                self.assertEqual(capacity.checkout_holds(payment.order_ref).count(), 1)  # slot kept
        self.assertEqual(sum(winners.values()), ROUNDS * 2)
        self.assertGreater(winners["release"], 0, winners)
        self.assertGreater(winners["activation"], 0, winners)
