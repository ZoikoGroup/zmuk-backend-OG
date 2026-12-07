"""Website checkout → Line: repair missed syncs and confirm activations.

Run periodically while MAIN_CHECKOUT_LINE_SYNC_ENABLED is on, e.g.:

    */15 * * * *  python manage.py sync_checkout_lines

1. Paid, logged-in checkouts made since MAIN_CHECKOUT_LINE_SYNC_SINCE whose
   activated SIMs have no Line yet get one (idempotent).
2. Checkout Lines still pending activation are read back from Transatel and
   become ACTIVE only when the subscriber is live (read-only call).

--dry-run lists what would be created without writing anything.

Only one run at a time (an overlapping run exits without doing anything),
at most MAIN_CHECKOUT_LINE_SYNC_READ_LIMIT supplier reads per run, and lines
still pending after MAIN_CHECKOUT_LINE_SYNC_OVERDUE_HOURS are flagged once
for Operations (Line events: checkout_line_activation_overdue).
"""

from django.core.management.base import BaseCommand

from apps.orders import line_sync
from core.jobs import single_run


class Command(BaseCommand):
    help = "Create missing Lines for website checkouts and confirm pending ones (read-only supplier calls)."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="Only report; change nothing.")

    def handle(self, *args, dry_run=False, **options):
        if dry_run:
            payments = list(line_sync.payments_to_repair())
            for payment in payments:
                self.stdout.write(f"Would sync {payment.order_ref} (user {payment.user_id})")
            self.stdout.write(self.style.SUCCESS(f"Would check {len(payments)} payment(s)."))
            return

        with single_run("sync_checkout_lines") as held:
            if not held:
                self.stdout.write(self.style.WARNING("Another run is still in progress; nothing done."))
                return
            stats = line_sync.run_repair()
        count = stats.counts.get
        style = self.style.WARNING if stats.failures else self.style.SUCCESS
        self.stdout.write(style(
            f"Checked {count('payments_checked', 0)} payment(s): {count('lines_created', 0)} line(s) created, "
            f"{count('conflicts', 0)} conflict(s), {count('lines_activated', 0)} line(s) confirmed active, "
            f"{count('overdue_flagged', 0)} flagged overdue, {len(stats.failures)} failed."))
