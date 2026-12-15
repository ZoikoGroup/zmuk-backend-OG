"""Email the returns team about refund deadlines (Returns CTO Addendum v1.1 Q10).

    python manage.py send_return_deadline_alerts             # run hourly from cron
    python manage.py send_return_deadline_alerts --dry-run   # show what would be sent; changes nothing
    python manage.py send_return_deadline_alerts --days 3    # "due soon" window (default RETURNS_DEADLINE_ALERT_DAYS)

Advisory only: nothing about a case is decided or refused here. Each alert is
sent once (overdue ones once per day) and recorded on the case.
"""

from django.core.management.base import BaseCommand

from apps.returns.services import alerts


class Command(BaseCommand):
    help = "Email the returns team about refund deadlines due soon, overdue, or needing review."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="List the alerts without sending or recording.")
        parser.add_argument("--days", type=int, default=None, help="'Due soon' window in days.")

    def handle(self, *args, **opts):
        dry = opts["dry_run"]
        found = alerts.collect(within=opts["days"], refresh=not dry)
        if not found:
            self.stdout.write("No new returns deadline alerts.")
            return
        for alert in found:
            self.stdout.write(alert.line())
        if dry:
            self.stdout.write(self.style.WARNING(f"Dry run: {len(found)} alert(s) not sent."))
            return
        if alerts.send(found):
            self.stdout.write(self.style.SUCCESS(f"Sent {len(found)} alert(s)."))
        else:
            self.stderr.write(self.style.ERROR("The alert email could not be sent; it will be retried next run."))
