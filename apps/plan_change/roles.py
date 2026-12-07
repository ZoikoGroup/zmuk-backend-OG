"""Staff roles for Change or upgrade plan (CTO v1.0 A6, V1.1 B4).

Operations operate the workflow; Finance alone approves the billing check;
Product/Legal maintain and approve the policy; dry-run testing is its own
permission. Groups are brought up to date after every `migrate`.
"""

from django.contrib.auth.models import Group, Permission

VIEW_ALL = [
    "view_planchangerequest", "view_planchangequote", "view_planchangeevent", "view_planchangeconsent",
    "view_planchangesuppliercommand", "view_planchangepolicy", "view_planchangerule",
]

ROLES = {
    "Plan change: Operations": ["operate_plan_change", "change_planchangerequest"] + VIEW_ALL,
    "Plan change: Finance billing approver": ["approve_plan_change_billing", "change_planchangerequest"] + VIEW_ALL,
    "Plan change: Policy editor": [
        "add_planchangepolicy", "change_planchangepolicy", "delete_planchangepolicy",
        "add_planchangerule", "change_planchangerule", "delete_planchangerule",
    ] + VIEW_ALL,
    "Plan change: Policy approver": [
        "approve_planchangepolicy", "publish_planchangepolicy", "change_planchangepolicy",
    ] + VIEW_ALL,
    "Plan change: Dry-run tester": ["dry_run_plan_change"] + VIEW_ALL,
}


def ensure_roles() -> dict:
    created = {}
    for name, codenames in ROLES.items():
        group, was_created = Group.objects.get_or_create(name=name)
        perms = list(Permission.objects.filter(content_type__app_label="plan_change", codename__in=codenames))
        missing = set(codenames) - {p.codename for p in perms}
        if missing:
            raise RuntimeError(f"Permissions not found (run migrate first): {sorted(missing)}")
        others = group.permissions.exclude(content_type__app_label="plan_change")
        group.permissions.set(list(others) + perms)
        created[name] = was_created
    return created
