"""Website checkout → Line: repair missed syncs and confirm activations.

Run periodically while MAIN_CHECKOUT_LINE_SYNC_ENABLED is on, e.g.:

    */15 * * * *  python manage.py sync_checkout_lines

1. Paid, logged-in checkouts made since MAIN_CHECKOUT_LINE_SYNC_SINCE whose
   activated SIMs have no Line yet get one (idempotent).
2. Checkout Lines still pending activation are read back from Transatel and
   become ACTIVE only when the subscriber is live (read-only call).

--dry-run lists what would be created without writing anything.
"""

from django.core.management.base import BaseCommand

from apps.orders import line_sync


class Command(BaseCommand):
    help = "Create missing Lines for website checkouts and confirm pending ones (read-only supplier calls)."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="Only report; change nothing.")

    def handle(self, *args, dry_run=False, **options):
        payments = list(line_sync.payments_to_repair())
        if dry_run:
            for payment in payments:
                self.stdout.write(f"Would sync {payment.order_ref} (user {payment.user_id})")
            self.stdout.write(self.style.SUCCESS(f"Would check {len(payments)} payment(s)."))
            return

        created = conflicts = 0
        for payment in payments:
            result = line_sync.sync_payment(payment)
            created += len(result.created)
            conflicts += len(result.conflicts)
        activated = sum(1 for line in line_sync.pending_lines() if line_sync.confirm_activation(line))
        self.stdout.write(self.style.SUCCESS(
            f"Checked {len(payments)} payment(s): {created} line(s) created, {conflicts} conflict(s), "
            f"{activated} line(s) confirmed active."))
