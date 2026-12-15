"""Immutable OrderItem snapshots (Returns Addendum v1.1 Q1, Q11)."""

from decimal import Decimal
from io import StringIO
from unittest import mock

from django.core.management import call_command
from django.test import TestCase, override_settings

from apps.orders import order_items
from apps.orders.models import CheckoutPayment, OrderItem
from apps.orders.test_sim_fulfilment import paid_payment, plan_line
from apps.orders.views import _process_checkout_payment
from apps.products.models import Product, ProductVariant
from apps.sim_orders.models import SimCartOrder


def variant(price="199.00", sku="PH-1"):
    product = Product.objects.create(name="Phone", slug=f"phone-{sku.lower()}")
    return ProductVariant.objects.create(product=product, price=Decimal(price), sku=sku)


def device_line(v, price, quantity=1, key=None):
    return {"type": "product", "id": v.pk, "variant_id": v.pk, "title": "Phone", "cartKey": key or f"product-{v.pk}",
            "quantity": quantity, "price": float(price), "_raw": {"type": "product"}}


class AllocateTests(TestCase):

    def test_largest_remainder_is_deterministic_and_exact(self):
        self.assertEqual(order_items.allocate(1000, [3333, 3333, 3334]), [333, 333, 334])
        self.assertEqual(order_items.allocate(100, [1, 1, 1]), [1, 1, 1])  # never more than the line
        self.assertEqual(sum(order_items.allocate(2000, [19900, 1499, 801])), 2000)
        self.assertEqual(order_items.allocate(0, [100]), [0])

    def test_ties_go_to_the_earlier_line(self):
        self.assertEqual(order_items.allocate(1, [100, 100]), [1, 0])


class BuildTests(TestCase):

    def test_device_and_plan_lines_with_coupon(self):
        v = variant()
        cart = [device_line(v, "199.00"), plan_line()]  # 199.00 + 14.99
        payment = paid_payment(cart=cart, amount_pence=19399)
        payment.payload["coupon"] = {"id": 1, "code": "SAVE20", "discount": "20.00"}
        payment.save()
        self.assertEqual(order_items.record_for_payment(payment), 2)
        device, plan = OrderItem.objects.filter(payment=payment).order_by("line_no")
        self.assertEqual(device.kind, OrderItem.Kind.PRODUCT)
        self.assertEqual(device.product_variant, v)
        self.assertEqual(device.sku, "PH-1")
        self.assertEqual(device.discount_pence + plan.discount_pence, 2000)
        self.assertEqual(device.paid_pence + plan.paid_pence, 19399)
        self.assertEqual(device.review_status, OrderItem.Review.OK)
        self.assertEqual(device.paid_vat_pence + device.paid_net_pence, device.paid_pence)
        self.assertEqual(device.provenance["vat_basis"], "assumed_standard_rate")

    def test_mismatch_with_amount_charged_is_flagged_not_guessed(self):
        v = variant()
        payment = paid_payment(cart=[device_line(v, "199.00")], amount_pence=15000)
        order_items.record_for_payment(payment)
        item = OrderItem.objects.get(payment=payment)
        self.assertEqual(item.unit_gross_pence, 19900)
        self.assertEqual(item.review_status, OrderItem.Review.NEEDS_REVIEW)
        self.assertIn("charged 15000", item.review_note)

    def test_unreadable_line_is_kept_for_review(self):
        payment = paid_payment(cart=[{"type": "product", "id": 999999, "quantity": "x"}], amount_pence=100)
        order_items.record_for_payment(payment)
        item = OrderItem.objects.get(payment=payment)
        self.assertEqual(item.review_status, OrderItem.Review.NEEDS_REVIEW)
        self.assertIn("invalid quantity", item.review_note)
        self.assertIn("no unit price", item.review_note)

    def test_idempotent_and_payload_unchanged(self):
        v = variant()
        payment = paid_payment(cart=[device_line(v, "199.00")], amount_pence=19900)
        before = dict(payment.payload)
        self.assertEqual(order_items.record_for_payment(payment), 1)
        self.assertEqual(order_items.record_for_payment(payment), 0)
        payment.refresh_from_db()
        self.assertEqual(payment.payload, before)

    def test_duplicate_cart_keys_stay_unique(self):
        v = variant()
        cart = [device_line(v, "10.00", key="k"), device_line(v, "10.00", key="k")]
        payment = paid_payment(cart=cart, amount_pence=2000)
        order_items.record_for_payment(payment)
        self.assertEqual(sorted(OrderItem.objects.values_list("origin_line_id", flat=True)), ["k", "k#1"])

    def test_items_are_immutable(self):
        v = variant()
        payment = paid_payment(cart=[device_line(v, "199.00")], amount_pence=19900)
        order_items.record_for_payment(payment)
        item = OrderItem.objects.get(payment=payment)
        item.paid_pence = 1
        with self.assertRaises(ValueError):
            item.save()
        with self.assertRaises(ValueError):
            item.save(update_fields=["paid_pence"])
        with self.assertRaises(ValueError):
            item.delete()
        item.review_status = OrderItem.Review.CONFIRMED
        item.save(update_fields=["review_status"])  # review fields only


@override_settings(SIM_FULFILMENT_MODE="off")
class CheckoutHookTests(TestCase):

    def test_processing_a_paid_order_writes_its_items(self):
        v = variant()
        payment = paid_payment(cart=[device_line(v, "199.00")], amount_pence=19900)
        _process_checkout_payment(payment)
        self.assertTrue(payment.processed)
        self.assertEqual(OrderItem.objects.filter(payment=payment).count(), 1)

    def test_a_snapshot_failure_never_stops_the_order(self):
        """The risk called out for B2: paid order must still complete (SIMs, receipt)."""
        payment = paid_payment(cart=[plan_line()])
        with mock.patch("apps.orders.order_items.build", side_effect=RuntimeError("boom")):
            _process_checkout_payment(payment)
        payment.refresh_from_db()
        self.assertTrue(payment.processed)
        self.assertEqual(payment.sim_status, CheckoutPayment.SIM_PENDING)
        self.assertEqual(SimCartOrder.objects.count(), 1)
        self.assertFalse(OrderItem.objects.filter(payment=payment).exists())

    @override_settings(ORDER_ITEMS_ON_PAYMENT_ENABLED=False)
    def test_kill_switch(self):
        payment = paid_payment(cart=[plan_line()])
        _process_checkout_payment(payment)
        self.assertFalse(OrderItem.objects.filter(payment=payment).exists())


class BackfillTests(TestCase):

    def test_dry_run_writes_nothing_then_real_run_writes(self):
        v = variant()
        good = paid_payment(cart=[device_line(v, "199.00")], amount_pence=19900)
        bad = paid_payment(cart=[device_line(v, "199.00")], amount_pence=100)
        CheckoutPayment.objects.create(email="x@example.com", amount_pence=100, payload={"cart": []})  # pending
        out = StringIO()
        call_command("backfill_order_items", "--dry-run", stdout=out)
        self.assertIn("2 orders checked: 1 clean, 1 need review. DRY RUN", out.getvalue())
        self.assertIn(bad.order_ref, out.getvalue())
        self.assertFalse(OrderItem.objects.exists())

        call_command("backfill_order_items", stdout=StringIO())
        self.assertEqual(OrderItem.objects.filter(payment=good, source=OrderItem.Source.BACKFILL).count(), 1)
        self.assertEqual(OrderItem.objects.get(payment=bad).review_status, OrderItem.Review.NEEDS_REVIEW)
        out = StringIO()
        call_command("backfill_order_items", stdout=out)  # nothing left to do
        self.assertIn("0 orders checked", out.getvalue())
