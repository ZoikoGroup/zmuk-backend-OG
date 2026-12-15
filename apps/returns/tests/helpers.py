"""Shared fixtures for returns, shipments and inventory tests."""

from datetime import timedelta
from decimal import Decimal

from django.contrib.auth.models import Group, User
from django.utils import timezone

from apps.orders import order_items
from apps.orders.models import OrderItem
from apps.orders.test_order_items import device_line, variant
from apps.orders.test_sim_fulfilment import paid_payment, plan_line
from apps.returns.roles import ensure_roles
from apps.shipments import services as shipments
from apps.shipments.models import DeliveryEvidence

E = DeliveryEvidence


def staff(name, *groups):
    ensure_roles()
    user = User.objects.create_user(name, f"{name}@zoiko.test", "pw", is_staff=True)
    for group in groups:
        user.groups.add(Group.objects.get(name=group))
    return User.objects.get(pk=user.pk)  # fresh permission cache


def device_order(quantity=1, price="199.00", with_plan=False, sku="PH-1", coupon_pence=0):
    v = variant(price=price, sku=sku)
    cart = [device_line(v, price, quantity)]
    if with_plan:
        cart.append(plan_line())
    gross = int(Decimal(price) * 100) * quantity + (1499 if with_plan else 0)
    payment = paid_payment(cart=cart, amount_pence=gross - coupon_pence)
    if coupon_pence:
        payment.payload["coupon"] = {"id": 1, "code": "C", "discount": f"{coupon_pence / 100:.2f}"}
        payment.save()
    order_items.record_for_payment(payment)
    items = list(OrderItem.objects.filter(payment=payment).order_by("line_no"))
    return payment, items, v


def delivered(payment, item, actor, *, days_ago=3, confirmed=True, safe_place=False):
    """A shipment with courier-confirmed (or unverified) delivery."""
    shipment = shipments.create_shipment(payment, actor=actor, items=[(item, item.quantity)], carrier="RM",
                                         tracking_reference=f"TRK{item.pk}{payment.pk}")
    when = timezone.now() - timedelta(days=days_ago)
    shipments.record_evidence(
        shipment, kind=E.Kind.DELIVERED,
        source=E.Source.COURIER_POD if confirmed else E.Source.STAFF_ENTRY, occurred_at=when, actor=actor,
        evidence_uri="https://courier.example/pod/1" if confirmed else "", safe_place=safe_place,
    )
    return shipment
