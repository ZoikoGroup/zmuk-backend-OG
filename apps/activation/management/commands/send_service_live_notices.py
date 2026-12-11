"""Send pending "your SIM is active" emails (CTO ZMUK-ACT-001 D7).

Run from cron, e.g. every 10 minutes. Does nothing unless
ACTIVATION_SERVICE_LIVE_NOTICE_ENABLED. Each notice is sent at most once; a
send that never finished is flagged FAILED for a person to check, never
retried automatically.
"""

from django.core.management.base import BaseCommand

from apps.activation.services.live_notice import enabled, run_pending


class Command(BaseCommand):
    help = "Send pending service-live notices (one email per activated line)."

    def handle(self, *args, **options):
        if not enabled():
            self.stdout.write("Service-live notices are switched off (ACTIVATION_SERVICE_LIVE_NOTICE_ENABLED).")
            return
        counts = run_pending()
        self.stdout.write(", ".join(f"{key}={value}" for key, value in counts.items()))
