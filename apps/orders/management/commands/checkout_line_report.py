"""Read-only report: which historical orders could, couldn't or already do have a Line.

Change plan CTO Addendum V1.1 §02 (inventory and reconciliation only; no
backfill, no email matching, nothing shown to customers).

    python manage.py checkout_line_report --out report.csv
    python manage.py checkout_line_report --since 2026-01-01 --until 2026-11-30 --out report.csv
    python manage.py checkout_line_report --check-supplier --supplier-limit 100 --out report.csv

Writes the CSV and prints a summary by category and source. Changes nothing
in the database; --check-supplier adds a read-only Transatel status lookup per
activated SIM (capped by --supplier-limit). The CSV holds no emails or names
and only masked SIM identifiers, but it is still internal: share it only with
the people named in the CTO decision.
"""

import sys

from django.core.management.base import BaseCommand

from apps.orders import reconciliation


class Command(BaseCommand):
    help = "Read-only inventory of historical orders vs Lines (V1.1 §02). Writes a CSV; changes nothing."

    def add_arguments(self, parser):
        parser.add_argument("--out", help="CSV file to write (default: print the CSV).")
        parser.add_argument("--since", help="Only orders created on/after this date (YYYY-MM-DD).")
        parser.add_argument("--until", help="Only orders created on/before this date (YYYY-MM-DD).")
        parser.add_argument("--check-supplier", action="store_true",
                            help="Also read each activated SIM's status from Transatel (read-only).")
        parser.add_argument("--supplier-limit", type=int, default=200, help="Max Transatel reads (default 200).")

    def handle(self, *args, out=None, since=None, until=None, check_supplier=False, supplier_limit=200, **options):
        report = reconciliation.build(since=since, until=until, check_supplier=check_supplier,
                                      supplier_limit=supplier_limit)
        if out:
            with open(out, "w", newline="", encoding="utf-8") as handle:
                report.write_csv(handle)
        else:
            report.write_csv(sys.stdout)

        summary = sys.stderr if not out else self.stdout
        summary.write(f"\n{len(report.rows)} row(s)\n")
        for category in reconciliation.CATEGORIES:
            summary.write(f"  {category:<26} {report.by_category.get(category, 0)}\n")
        summary.write("By ownership (CTO V1.4 §05; only VERIFIED_ACCOUNT_OWNED may count towards a limit):\n")
        for ownership in reconciliation.OWNERSHIP_CLASSES:
            summary.write(f"  {ownership:<26} {report.by_ownership.get(ownership, 0)}\n")
        summary.write("By source:\n")
        for source, count in sorted(report.by_source.items()):
            summary.write(f"  {source:<26} {count}\n")
        if out:
            self.stdout.write(self.style.SUCCESS(f"Written to {out}. Nothing in the database was changed."))
