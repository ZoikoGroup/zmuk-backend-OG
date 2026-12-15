"""Delete expired guest return links and sessions (Returns CTO Addendum v1.1 Q14).

    python manage.py purge_return_access              # older than RETURNS_ACCESS_RETENTION_HOURS (24)
    python manage.py purge_return_access --hours 48

Run hourly from cron. Only access credentials are deleted: return cases,
notices, events and refund records are kept under the DPO schedule.
"""

from django.core.management.base import BaseCommand

from apps.returns.services import guest_access


class Command(BaseCommand):
    help = "Delete guest return links and sessions that ended more than N hours ago."

    def add_arguments(self, parser):
        parser.add_argument("--hours", type=int, default=None)

    def handle(self, *args, **opts):
        links, sessions = guest_access.purge(opts["hours"])
        self.stdout.write(self.style.SUCCESS(f"Deleted {links} links and {sessions} sessions."))
