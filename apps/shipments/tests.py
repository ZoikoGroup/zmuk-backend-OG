"""Shipments and delivery evidence (Returns Addendum v1.1 Q2, Q3; acceptance test 04)."""

from datetime import timedelta

from django.test import TestCase
from django.utils import timezone

from apps.returns.tests.helpers import delivered, device_order, staff
from apps.shipments import services
from apps.shipments.models import DeliveryEvidence, Shipment

E = DeliveryEvidence


class ShipmentTests(TestCase):

    def setUp(self):
        self.ops = staff("ops", "Fulfilment: Delivery evidence")
        self.reviewer = staff("rev", "Fulfilment: Evidence second reviewer")
        self.payment, self.items, _ = device_order(quantity=2)
        self.item = self.items[0]

    def test_cannot_ship_more_than_bought_or_another_orders_item(self):
        services.create_shipment(self.payment, actor=self.ops, items=[(self.item, 2)])
        with self.assertRaises(services.EvidenceRefused) as ctx:
            services.create_shipment(self.payment, actor=self.ops, items=[(self.item, 1)])
        self.assertEqual(ctx.exception.code, "OVER_SHIPPED")
        other, other_items, _ = device_order(sku="PH-2")
        with self.assertRaises(services.EvidenceRefused):
            services.create_shipment(self.payment, actor=self.ops, items=[(other_items[0], 1)])

    def test_needs_permission(self):
        nobody = staff("nobody")
        with self.assertRaises(services.EvidenceRefused):
            services.create_shipment(self.payment, actor=nobody, items=[(self.item, 1)])

    def test_courier_pod_is_courier_confirmed(self):
        delivered(self.payment, self.item, self.ops)
        pos = services.delivery_position(self.item)
        self.assertEqual(pos.state, "courier_confirmed")
        self.assertFalse(pos.needs_adjudication)
        self.assertIsNotNone(pos.received_on)
        self.assertEqual(Shipment.objects.get().status, Shipment.Status.DELIVERED)

    def test_staff_date_without_evidence_is_unverified(self):
        delivered(self.payment, self.item, self.ops, days_ago=1, confirmed=False)
        pos = services.delivery_position(self.item)
        self.assertEqual(pos.state, "unverified")
        self.assertTrue(pos.needs_adjudication)

    def test_missing_evidence_safe_place_and_split_parcels_need_a_person(self):
        self.assertEqual(services.delivery_position(self.item).state, "missing")
        s1 = services.create_shipment(self.payment, actor=self.ops, items=[(self.item, 1)], carrier="RM",
                                       tracking_reference="A1")
        partial = services.delivery_position(self.item)
        self.assertEqual(partial.state, "partial")
        s2 = services.create_shipment(self.payment, actor=self.ops, items=[(self.item, 1)], carrier="RM",
                                       tracking_reference="A2")
        now = timezone.now()
        for s, safe in ((s1, False), (s2, True)):
            services.record_evidence(s, kind=E.Kind.DELIVERED, source=E.Source.COURIER_POD,
                                     occurred_at=now - timedelta(days=2 if s is s1 else 1), actor=self.ops,
                                     evidence_uri="https://pod", safe_place=safe)
        pos = services.delivery_position(self.item)
        self.assertEqual(pos.state, "courier_confirmed")
        self.assertTrue(pos.needs_adjudication)  # multi-parcel + safe place
        self.assertIn("multi-parcel delivery", pos.reasons)
        self.assertEqual(pos.received_on, services.uk_date(now - timedelta(days=1)))  # last parcel decides

    def test_dispute_routes_to_adjudication_until_resolved(self):
        shipment = delivered(self.payment, self.item, self.ops)
        services.record_evidence(shipment, kind=E.Kind.CUSTOMER_DISPUTE, source=E.Source.CUSTOMER,
                                 occurred_at=timezone.now(), actor=None, note="Never arrived")
        self.assertEqual(services.delivery_position(self.item).state, "disputed")

        resolution = services.record_evidence(
            shipment, kind=E.Kind.DISPUTE_RESOLVED, source=E.Source.COURIER_TRACKING_CHECK,
            occurred_at=timezone.now(), actor=self.ops, evidence_hash="abc", adverse_to_customer=True)
        self.assertEqual(resolution.second_review, E.SecondReview.PENDING)
        self.assertEqual(services.delivery_position(self.item).state, "disputed")  # not effective yet

        with self.assertRaises(services.EvidenceRefused):
            services.second_review(resolution, actor=self.ops, approve=True, note="me")  # no permission
        both = staff("both", "Fulfilment: Delivery evidence", "Fulfilment: Evidence second reviewer")
        mine = services.record_evidence(shipment, kind=E.Kind.OVERRIDE, source=E.Source.COURIER_TRACKING_CHECK,
                                        occurred_at=timezone.now(), actor=both, evidence_hash="x")
        with self.assertRaises(services.EvidenceRefused) as ctx:
            services.second_review(mine, actor=both, approve=True, note="ok")
        self.assertEqual(ctx.exception.code, "SAME_PERSON")

        services.second_review(resolution, actor=self.reviewer, approve=True, note="POD photo matches address")
        self.assertEqual(services.delivery_position(self.item).state, "courier_confirmed")

    def test_backdated_staff_entry_needs_second_review(self):
        shipment = services.create_shipment(self.payment, actor=self.ops, items=[(self.item, 2)])
        ev = services.record_evidence(shipment, kind=E.Kind.DELIVERED, source=E.Source.STAFF_ENTRY,
                                      occurred_at=timezone.now() - timedelta(days=10), actor=self.ops)
        self.assertEqual(ev.second_review, E.SecondReview.PENDING)
        self.assertIn("backdated", ev.second_review_reason)
        self.assertEqual(services.delivery_position(self.item).state, "missing")

    def test_evidence_is_append_only(self):
        shipment = delivered(self.payment, self.item, self.ops)
        ev = shipment.evidence.first()
        ev.note = "edited"
        with self.assertRaises(ValueError):
            ev.save()
        with self.assertRaises(ValueError):
            ev.delete()

    def test_future_time_refused(self):
        shipment = services.create_shipment(self.payment, actor=self.ops, items=[(self.item, 1)])
        with self.assertRaises(services.EvidenceRefused):
            services.record_evidence(shipment, kind=E.Kind.DELIVERED, source=E.Source.COURIER_POD,
                                     occurred_at=timezone.now() + timedelta(days=1), actor=self.ops,
                                     evidence_uri="x")
