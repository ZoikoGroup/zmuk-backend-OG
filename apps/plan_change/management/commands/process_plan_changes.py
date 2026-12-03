"""Move plan changes along on time. Run periodically, e.g. every 15 minutes:

    */15 * * * *  python manage.py process_plan_changes

* At each change's cancellation cut-off: customer cancellation closes and
  network + billing work starts (a supplier work item for real changes).
* On/after the effective date: the status follows the network and billing
  confirmations; EFFECTIVE only when both are in (CTO V1.1 B3).

Nothing is sent to Transatel. Only one run at a time (a second, overlapping
run exits without doing anything). A change that keeps failing goes to
MANUAL_REVIEW after PLAN_CHANGE_SCHEDULER_MAX_FAILURES tries.
"""

from django.core.management.base import BaseCommand

from apps.plan_change.services.transitions import process_due
from apps.sim_change.services import line_lock
from core.jobs import single_run


class Command(BaseCommand):
    help = "Start supplier/billing work at the cut-off and settle plan changes on their effective date."

    def handle(self, *args, **options):
        with single_run("process_plan_changes") as held:
            if not held:
                self.stdout.write(self.style.WARNING("Another run is still in progress; nothing done."))
                return
            result = process_due()
            # Same 15-minute cadence: alert Operations once about any stuck
            # line lock (plan change, SIM change). Never releases one.
            stuck = line_lock.alert_stuck_locks()
        if stuck:
            self.stdout.write(self.style.WARNING(f"Alerted Operations about {stuck} stuck line lock(s)."))
        style = self.style.WARNING if result["failed"] else self.style.SUCCESS
        self.stdout.write(style(
            f"Started work on {result['started']} change(s); {result['settled']} changed status; "
            f"{result['failed']} failed; {result['sent_to_review']} sent to review."))
