"""Staff roles for the two-person line-slot release (CTO Addendum V1.4 §6.3).

Finance verifies the Stripe refund; Operations confirms nothing was
provisioned and releases. Different people must hold the two steps (the
service also refuses the same person doing both). Groups are brought up to
date after every `migrate`.
"""

from django.contrib.auth.models import Group, Permission

VIEW = ["view_lineslotrelease", "view_checkoutpayment"]

ROLES = {
    "Line slot release: Finance": ["verify_slot_release_refund", "add_lineslotrelease",
                                   "change_lineslotrelease"] + VIEW,
    "Line slot release: Operations": ["confirm_slot_release_operations", "change_lineslotrelease"] + VIEW,
}


def ensure_roles() -> dict:
    created = {}
    for name, codenames in ROLES.items():
        group, was_created = Group.objects.get_or_create(name=name)
        perms = list(Permission.objects.filter(content_type__app_label="orders", codename__in=codenames))
        missing = set(codenames) - {p.codename for p in perms}
        if missing:
            raise RuntimeError(f"Permissions not found (run migrate first): {sorted(missing)}")
        others = group.permissions.exclude(content_type__app_label="orders")
        group.permissions.set(list(others) + perms)
        created[name] = was_created
    return created
