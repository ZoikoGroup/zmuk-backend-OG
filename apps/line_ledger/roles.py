"""Finance roles for the line commercial ledger (Change plan V1.1 B1).

Each role is a Django group, brought up to date after every `migrate`.
Admins put staff in the right group; a person also needs `is_staff`.
Entry and review are separate roles; even someone in both groups can never
approve a record they entered themselves.
"""

from django.contrib.auth.models import Group, Permission

ROLES = {
    "Ledger: Finance entry": [
        "enter_commercial_record", "add_linecommercialrecord", "change_linecommercialrecord",
        "delete_linecommercialrecord", "view_linecommercialrecord",
    ],
    "Ledger: Finance reviewer": [
        "review_commercial_record", "change_linecommercialrecord", "view_linecommercialrecord",
    ],
    "Ledger: View only": ["view_linecommercialrecord"],
}


def ensure_roles() -> dict:
    """Create the groups and set exactly their line_ledger permissions. Idempotent."""
    created = {}
    for name, codenames in ROLES.items():
        group, was_created = Group.objects.get_or_create(name=name)
        perms = list(Permission.objects.filter(content_type__app_label="line_ledger", codename__in=codenames))
        missing = set(codenames) - {p.codename for p in perms}
        if missing:
            raise RuntimeError(f"Permissions not found (run migrate first): {sorted(missing)}")
        others = group.permissions.exclude(content_type__app_label="line_ledger")
        group.permissions.set(list(others) + perms)
        created[name] = was_created
    return created
