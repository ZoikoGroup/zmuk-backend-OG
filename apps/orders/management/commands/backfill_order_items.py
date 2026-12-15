"""Rebuild OrderItem snapshots for historical paid checkouts (Returns Addendum v1.1 Q1).

    python manage.py backfill_order_items --dry-run          # report only, writes nothing
    python manage.py backfill_order_items --dry-run --csv out.csv
    python manage.py backfill_order_items                    # write
    python manage.py backfill_order_items --order CHK-1234ABCD

Only paid orders without items are considered. Each is rebuilt
deterministically from its stored payload with the same code the live
checkout uses (apps/orders/order_items.py). Orders whose lines can't be read
or don't add up to the amount charged are written (or, in a dry run, listed)
as needs_review for Finance; nothing is guessed and payloads are never changed.
"""

import csv

from django.core.management.base import BaseCommand

from apps.orders import order_items
from apps.orders.models import CheckoutPayment, OrderItem


class Command(BaseCommand):
    help = "Rebuild immutable order item snapshots for paid checkouts (dry run first)."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="Report only; write nothing.")
        parser.add_argument("--order", default="", help="Only this order reference.")
        parser.add_argument("--limit", type=int, default=0, help="At most this many orders.")
        parser.add_argument("--csv", default="", help="Write the per-order report to this CSV file.")

    def handle(self, *args, **opts):
        dry = opts["dry_run"]
        qs = (CheckoutPayment.objects.filter(status=CheckoutPayment.STATUS_PAID)
              .exclude(items__isnull=False).order_by("created_at"))
        if opts["order"]:
            qs = qs.filter(order_ref=opts["order"].strip())
        if opts["limit"]:
            qs = qs[: opts["limit"]]

        report, clean, review, written = [], 0, 0, 0
        for payment in qs.iterator():
            try:
                rows = order_items.build(payment, OrderItem.Source.BACKFILL)
            except Exception as exc:  # report and carry on; never abort the run
                report.append([payment.order_ref, 0, "error", f"{type(exc).__name__}: {exc}"[:500]])
                review += 1
                continue
            flagged = [r for r in rows if r.review_status == OrderItem.Review.NEEDS_REVIEW]
            state = "needs_review" if (flagged or not rows) else "ok"
            note = (flagged[0].review_note if flagged else ("no cart lines" if not rows else ""))[:500]
            report.append([payment.order_ref, len(rows), state, note])
            if state == "ok":
                clean += 1
            else:
                review += 1
            if not dry and rows:
                written += order_items.record_for_payment(payment, OrderItem.Source.BACKFILL)

        if opts["csv"]:
            with open(opts["csv"], "w", newline="", encoding="utf-8") as fh:
                writer = csv.writer(fh)
                writer.writerow(["order_ref", "lines", "result", "note"])
                writer.writerows(report)

        for ref, lines, state, note in report:
            if state != "ok":
                self.stdout.write(f"  {ref}: {state} ({lines} lines) {note}")
        mode = "DRY RUN — nothing written" if dry else f"{written} items written"
        self.stdout.write(self.style.SUCCESS(
            f"{len(report)} orders checked: {clean} clean, {review} need review. {mode}."
        ))
