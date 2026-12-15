"""Staff roles for returns, refunds, delivery evidence and stock (Addendum v1.1 Q3, Q4, Q7, Q8).

Each role is a Django group, brought up to date after every `migrate`.
Admins put staff in the right group; a person also needs `is_staff`.
Separation of duties is enforced in the services (different people for
assessor / Finance maker / Finance checker, record / second review,
stock opening / verification, intake agent / supervisor) — so being in two
groups never lets one person do both halves of a control.
"""

from django.contrib.auth.models import Group, Permission

ROLES = {
    "Returns: Operations assessor": [
        ("returns", "assess_return"), ("returns", "manage_return_logistics"), ("returns", "view_returncase"),
        ("returns", "view_returnitem"), ("returns", "view_returnevent"), ("orders", "view_orderitem"),
        ("shipments", "view_shipment"), ("shipments", "view_deliveryevidence"),
    ],
    "Returns: Finance maker": [
        ("returns", "make_refund_allocation"), ("returns", "record_stripe_refund"),
        ("returns", "view_returncase"), ("returns", "view_refundallocation"), ("returns", "view_striperefund"),
        ("returns", "view_manualrefundentry"), ("orders", "review_order_item"), ("orders", "view_orderitem"),
    ],
    "Returns: Finance checker": [
        ("returns", "check_refund_allocation"), ("returns", "view_returncase"),
        ("returns", "view_refundallocation"), ("returns", "view_striperefund"),
        ("returns", "view_manualrefundentry"), ("orders", "view_orderitem"),
    ],
    "Returns: Customer care": [
        ("returns", "record_return_intake"), ("returns", "verify_return_intake"),
        ("returns", "view_returnintake"), ("returns", "view_returncase"), ("orders", "view_orderitem"),
    ],
    "Returns: Customer care supervisor": [
        ("returns", "supervise_return_intake"), ("returns", "view_returnintake"),
    ],
    "Fulfilment: Delivery evidence": [
        ("shipments", "record_delivery_evidence"), ("shipments", "view_shipment"),
        ("shipments", "view_deliveryevidence"), ("orders", "view_orderitem"),
    ],
    "Fulfilment: Evidence second reviewer": [
        ("shipments", "second_review_delivery_evidence"), ("shipments", "view_shipment"),
        ("shipments", "view_deliveryevidence"),
    ],
    "Inventory: Operations": [
        ("inventory", "record_stock_opening"), ("inventory", "disposition_quarantine"),
        ("inventory", "view_stockposition"), ("inventory", "view_stockmovement"),
        ("inventory", "view_stockreservation"),
    ],
    "Inventory: Finance verifier": [
        ("inventory", "verify_stock_opening"), ("inventory", "view_stockposition"),
        ("inventory", "view_stockmovement"),
    ],
}

APP_LABELS = {"returns", "shipments", "inventory", "orders"}


def ensure_roles() -> dict:
    """Create the groups and set exactly their permissions in these apps. Idempotent."""
    created = {}
    for name, wanted in ROLES.items():
        group, was_created = Group.objects.get_or_create(name=name)
        perms = []
        for app_label, codename in wanted:
            perm = Permission.objects.filter(content_type__app_label=app_label, codename=codename).first()
            if perm is None:
                raise RuntimeError(f"Permission {app_label}.{codename} not found (run migrate first)")
            perms.append(perm)
        others = group.permissions.exclude(content_type__app_label__in=APP_LABELS)
        group.permissions.set(list(others) + perms)
        created[name] = was_created
    return created
