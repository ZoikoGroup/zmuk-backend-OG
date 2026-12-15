from django.apps import AppConfig
from django.db.models.signals import post_migrate


def _ensure_roles(sender, **kwargs):
    from .roles import ensure_roles

    ensure_roles()


class ReturnsConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.returns"
    label = "returns"
    verbose_name = "Returns, refunds & repairs"

    def ready(self):
        post_migrate.connect(_ensure_roles, sender=self, dispatch_uid="returns_ensure_roles")
