"""Returns and stock under real concurrency (Addendum v1.1 §06 tests 01 and 05).

Several database connections start at the same instant (threads at a
barrier). Needs PostgreSQL; skipped on SQLite, which serialises writes.

  * concurrent partial returns can never exceed the purchased units;
  * concurrent refund proposals can never exceed what was paid for the item;
  * two simultaneous stock holds never oversell the last unit;
  * duplicate commits never move stock twice.
"""

from unittest import skipUnless

from django.db import connection
from django.test import TransactionTestCase, override_settings

from apps.inventory import services as inventory
from apps.inventory.models import StockMovement, StockPosition
from apps.orders.test_line_cap_concurrency import race
from apps.orders.test_sim_fulfilment import paid_payment
from apps.returns.models import RefundAllocation, ReturnCase, ReturnItem
from apps.returns.services import cases, refunds
from apps.returns.tests.helpers import device_order, staff

ROUNDS = 3


@skipUnless(connection.vendor == "postgresql", "needs PostgreSQL (row locks across connections)")
@override_settings(RETURNS_REFUND_RECORDING_ENABLED=True)
class ReturnsConcurrencyTests(TransactionTestCase):
    serialized_rollback = False

    def test_concurrent_partial_returns_never_exceed_units(self):
        for n in range(ROUNDS):
            payment, items, _ = device_order(quantity=2, sku=f"C{n}")
            item = items[0]

            def open_one():
                return cases.create_case(payment, items=[(item, 1)], reason=ReturnCase.Reason.FAULTY,
                                         channel=ReturnCase.Channel.PORTAL_GUEST)

            results = race(*[open_one] * 4)
            ok = [r for r in results if isinstance(r, ReturnCase)]
            refused = [r for r in results if isinstance(r, cases.CaseRefused)]
            self.assertEqual(len(ok), 2, results)
            self.assertEqual(len(refused), 2, results)
            self.assertEqual(sum(ReturnItem.objects.filter(order_item=item).values_list("quantity", flat=True)), 2)

    def test_concurrent_refund_proposals_respect_item_cap(self):
        assessor = staff("assessor", "Returns: Operations assessor")
        makers = [staff(f"maker{i}", "Returns: Finance maker") for i in range(3)]
        payment, items, _ = device_order(quantity=1, price="100.00")
        case = cases.create_case(payment, items=[(items[0], 1)], reason=ReturnCase.Reason.FAULTY,
                                 channel=ReturnCase.Channel.PORTAL_GUEST)
        cases.decide_entitlement(case, actor=assessor, decision=ReturnCase.Entitlement.UPHELD)
        ri = case.items.get()

        def propose(maker):
            return lambda: refunds.propose_allocation(
                ReturnCase.objects.get(pk=case.pk), actor=maker, basis="race",
                lines=[(ri, items[0], 6000, RefundAllocation.Kind.ITEM)])

        results = race(*[propose(m) for m in makers])
        self.assertEqual(sum(1 for r in results if isinstance(r, list)), 1, results)
        total = sum(RefundAllocation.objects.values_list("amount_pence", flat=True))
        self.assertLessEqual(total, 10000)

    def test_two_holds_for_the_last_unit_never_oversell(self):
        ops = staff("ops", "Inventory: Operations")
        fin = staff("fin", "Inventory: Finance verifier")
        _, _, variant = device_order(sku="LAST")
        inventory.record_opening(variant, 1, actor=ops, source_ref="Sheet")
        inventory.verify_opening(variant, actor=fin)
        for _ in range(ROUNDS):
            StockPosition.objects.filter(variant=variant).update(allocated=0)
            payments = [paid_payment(), paid_payment()]
            results = race(*[(lambda p=p: inventory.reserve(p, [("l", variant.pk, 1)])) for p in payments])
            self.assertEqual(sum(1 for r in results if isinstance(r, list)), 1, results)
            self.assertEqual(StockPosition.objects.get(variant=variant).allocated, 1)

    def test_duplicate_commits_move_stock_once(self):
        ops = staff("ops", "Inventory: Operations")
        fin = staff("fin", "Inventory: Finance verifier")
        _, _, variant = device_order(sku="DUP")
        inventory.record_opening(variant, 2, actor=ops, source_ref="Sheet")
        inventory.verify_opening(variant, actor=fin)
        hold = inventory.reserve(paid_payment(), [("l", variant.pk, 1)])[0]
        results = race(*[lambda: inventory.commit(hold)] * 3)
        self.assertFalse([r for r in results if isinstance(r, Exception)], results)
        self.assertEqual(StockMovement.objects.filter(kind=StockMovement.Kind.COMMIT_SALE).count(), 1)
        pos = StockPosition.objects.get(variant=variant)
        self.assertEqual((pos.on_hand, pos.allocated), (1, 0))
