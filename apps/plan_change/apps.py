from django.apps import AppConfig
from django.db.models.signals import post_migrate


def _ensure_roles(sender, **kwargs):
    from .roles import ensure_roles

    ensure_roles()


class PlanChangeConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.plan_change"
    label = "plan_change"
    verbose_name = "Change or upgrade plan"

    def ready(self):
        post_migrate.connect(_ensure_roles, sender=self, dispatch_uid="plan_change_ensure_roles")
