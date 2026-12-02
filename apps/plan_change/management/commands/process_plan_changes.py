"""Move plan changes along on time. Run periodically, e.g. every 15 minutes:

    */15 * * * *  python manage.py process_plan_changes

* At each change's cancellation cut-off: customer cancellation closes and
  network + billing work starts (a supplier work item for real changes).
* On/after the effective date: the status follows the network and billing
  confirmations; EFFECTIVE only when both are in (CTO V1.1 B3).

Nothing is sent to Transatel.
"""

from django.core.management.base import BaseCommand

from apps.plan_change.services.transitions import process_due


class Command(BaseCommand):
    help = "Start supplier/billing work at the cut-off and settle plan changes on their effective date."

    def handle(self, *args, **options):
        result = process_due()
        self.stdout.write(self.style.SUCCESS(
            f"Started work on {result['started']} change(s); {result['settled']} changed status."))
