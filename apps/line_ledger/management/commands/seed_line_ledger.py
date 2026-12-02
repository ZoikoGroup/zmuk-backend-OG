"""Snapshot existing paid Add a New Number orders into the ledger.

New orders are seeded automatically when their line is created. Run this
once for lines created before the ledger existed. Safe to run again: lines
that already have any ledger record are skipped.

    python manage.py seed_line_ledger --dry-run
    python manage.py seed_line_ledger
"""

from django.core.management.base import BaseCommand

from apps.add_line.models import AddLineOrder
from apps.line_ledger import services
from apps.line_ledger.models import LineCommercialRecord


class Command(BaseCommand):
    help = "Seed the line commercial ledger from paid Add a New Number orders (idempotent)."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="Only report what would be seeded.")

    def handle(self, *args, dry_run=False, **options):
        orders = (AddLineOrder.objects.filter(payment_status=AddLineOrder.PaymentStatus.PAID, line__isnull=False)
                  .exclude(line__in=LineCommercialRecord.objects.values("line"))
                  .select_related("line"))
        seeded = skipped = 0
        for order in orders:
            if dry_run:
                self.stdout.write(f"Would seed line {order.line.uuid} from {order.order_reference}")
                seeded += 1
                continue
            if services.seed_from_add_line_order(order) is not None:
                seeded += 1
            else:
                skipped += 1
                self.stdout.write(self.style.WARNING(f"Not seeded: {order.order_reference} (see log)"))
        verb = "Would seed" if dry_run else "Seeded"
        self.stdout.write(self.style.SUCCESS(f"{verb} {seeded} line(s); {skipped} skipped."))
