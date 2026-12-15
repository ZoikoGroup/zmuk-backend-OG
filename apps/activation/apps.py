from django.apps import AppConfig


class ActivationConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'apps.activation'

    def ready(self):
        # "Your SIM is active" email once a line is confirmed live (D7). The
        # receiver does nothing unless ACTIVATION_SERVICE_LIVE_NOTICE_ENABLED.
        from apps.add_line import signals

        from .services.live_notice import on_line_activated

        signals.line_activated.connect(on_line_activated, dispatch_uid="activation_service_live_notice")
