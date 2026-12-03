from django.apps import AppConfig
from django.db.models.signals import post_migrate


def _ensure_roles(sender, **kwargs):
    from .roles import ensure_roles

    ensure_roles()


class LineLedgerConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.line_ledger"
    label = "line_ledger"
    verbose_name = "Line commercial ledger"

    def ready(self):
        from apps.add_line import signals

        from .services import on_line_activated, on_line_created

        # Snapshot every paid Add a New Number / Switch & Save order's line.
        signals.line_created.connect(on_line_created, dispatch_uid="line_ledger_seed_from_add_line_order")
        # Prove the start date once Transatel confirms a line live (V1.2 5.2).
        signals.line_activated.connect(on_line_activated, dispatch_uid="line_ledger_record_activation")
        post_migrate.connect(_ensure_roles, sender=self, dispatch_uid="line_ledger_ensure_roles")
