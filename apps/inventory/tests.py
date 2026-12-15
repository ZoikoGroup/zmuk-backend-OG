"""Device stock ledger, holds and quarantine (CTO v1.0 §05, Addendum v1.1 Q4)."""

from django.db import IntegrityError, transaction
from django.test import TestCase

from apps.inventory import services
from apps.inventory.models import StockMovement, StockPosition, StockReservation
from apps.orders.test_order_items import variant
from apps.orders.test_sim_fulfilment import paid_payment
from apps.returns.tests.helpers import staff


class InventoryTests(TestCase):

    def setUp(self):
        self.ops = staff("ops", "Inventory: Operations")
        self.fin = staff("fin", "Inventory: Finance verifier")
        self.v = variant()

    def opened(self, qty=3):
        services.record_opening(self.v, qty, actor=self.ops, source_ref="Count sheet 2026-12-11")
        services.verify_opening(self.v, actor=self.fin)
        return StockPosition.objects.get(variant=self.v)

    def test_opening_needs_two_different_people(self):
        services.record_opening(self.v, 5, actor=self.ops, source_ref="Sheet A")
        both = staff("both", "Inventory: Operations", "Inventory: Finance verifier")
        with self.assertRaises(services.InventoryRefused):
            services.verify_opening(self.v, actor=self.ops)  # no permission
        other = variant(sku="PH-9")
        services.record_opening(other, 1, actor=both, source_ref="Sheet B")
        with self.assertRaises(services.InventoryRefused) as ctx:
            services.verify_opening(other, actor=both)
        self.assertEqual(ctx.exception.code, "SAME_PERSON")
        with self.assertRaises(services.InventoryRefused):
            services.record_opening(self.v, 5, actor=self.ops, source_ref="again")

    def test_unverified_stock_cannot_be_reserved(self):
        services.record_opening(self.v, 5, actor=self.ops, source_ref="Sheet A")
        with self.assertRaises(services.InventoryRefused) as ctx:
            services.reserve(paid_payment(), [("l1", self.v.pk, 1)])
        self.assertEqual(ctx.exception.code, "STOCK_NOT_VERIFIED")

    def test_reserve_is_all_or_nothing_and_idempotent(self):
        self.opened(3)
        other = variant(sku="PH-2")
        payment = paid_payment()
        with self.assertRaises(services.InventoryRefused):
            services.reserve(payment, [("a", self.v.pk, 2), ("b", other.pk, 1)])  # other has no stock
        self.assertEqual(StockPosition.objects.get(variant=self.v).allocated, 0)
        held = services.reserve(payment, [("a", self.v.pk, 2)])
        again = services.reserve(payment, [("a", self.v.pk, 2)])
        self.assertEqual(held[0].pk, again[0].pk)
        self.assertEqual(StockPosition.objects.get(variant=self.v).allocated, 2)
        with self.assertRaises(services.InventoryRefused) as ctx:
            services.reserve(paid_payment(), [("a", self.v.pk, 2)])
        self.assertEqual(ctx.exception.code, "OUT_OF_STOCK")

    def test_commit_once_and_release_rules(self):
        self.opened(3)
        hold = services.reserve(paid_payment(), [("a", self.v.pk, 2)])[0]
        services.commit(hold)
        services.commit(hold)  # retry: no second movement
        pos = StockPosition.objects.get(variant=self.v)
        self.assertEqual((pos.on_hand, pos.allocated), (1, 0))
        self.assertEqual(StockMovement.objects.filter(kind=StockMovement.Kind.COMMIT_SALE).count(), 1)
        with self.assertRaises(services.InventoryRefused):
            services.release(hold, reason="late")  # a sale is never "released"
        services.cancel_sale(hold, actor=self.ops, reason="Cancelled before dispatch")
        self.assertEqual(StockPosition.objects.get(variant=self.v).on_hand, 3)

        hold2 = services.reserve(paid_payment(), [("b", self.v.pk, 1)])[0]
        services.release(hold2, reason="Stripe: canceled")
        services.release(hold2, reason="retry")
        self.assertEqual(StockPosition.objects.get(variant=self.v).allocated, 0)
        with self.assertRaises(services.InventoryRefused):
            services.commit(hold2)

    def test_expiry_never_releases_paid_or_processing(self):
        self.assertEqual(services.expiry_action("canceled"), "release")
        self.assertEqual(services.expiry_action("requires_payment_method"), "cancel_then_release")
        for status in ("processing", "succeeded", "requires_capture"):
            self.assertEqual(services.expiry_action(status), "keep")
        self.assertEqual(services.expiry_action(None), "stuck")
        self.opened(1)
        hold = services.reserve(paid_payment(), [("a", self.v.pk, 1)])[0]
        services.mark_stuck(hold, reason="Stripe unreachable")
        self.assertEqual(StockReservation.objects.get(pk=hold.pk).status, StockReservation.Status.STUCK)
        self.assertEqual(StockPosition.objects.get(variant=self.v).allocated, 1)  # still held

    def test_returns_go_to_quarantine_never_straight_to_stock(self):
        self.opened(1)
        services.receive_return(self.v, 1, reference="RET-X", key="RET-X:1", actor=self.ops)
        services.receive_return(self.v, 1, reference="RET-X", key="RET-X:1", actor=self.ops)  # idempotent
        pos = StockPosition.objects.get(variant=self.v)
        self.assertEqual((pos.on_hand, pos.quarantined), (1, 1))
        services.disposition_quarantine(self.v, 1, to="stock", actor=self.ops, reason="Inspected OK", key="k1")
        pos.refresh_from_db()
        self.assertEqual((pos.on_hand, pos.quarantined), (2, 0))
        with self.assertRaises(services.InventoryRefused):
            services.disposition_quarantine(self.v, 1, to="damaged", actor=self.ops, reason="x", key="k2")

    def test_database_refuses_oversell_and_edits(self):
        pos = self.opened(1)
        pos.allocated = 2
        with self.assertRaises(IntegrityError), transaction.atomic():
            pos.save()
        movement = StockMovement.objects.first()
        with self.assertRaises(ValueError):
            movement.save()
