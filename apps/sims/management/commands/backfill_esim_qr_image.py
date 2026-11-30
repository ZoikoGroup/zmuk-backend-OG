"""DISABLED: used to write eSIM QR PNG files into media storage.

CTO Directive 28 Nov 2026 (R1 / U3): QR images saved as
media/esim_qr/YYYY/MM/<ICCID>.png were publicly reachable at guessable URLs.
No QR image files may be created any more; customers will retrieve eSIM
details through the secure service (R2), and existing files are cleaned up
under the audited R3 plan. This command now refuses to run.
"""

from django.core.management.base import BaseCommand, CommandError


class Command(BaseCommand):
    help = "Disabled (CTO Directive 28 Nov 2026): eSIM QR image files are no longer written."

    def add_arguments(self, parser):
        parser.add_argument("--iccid", type=str, default="")
        parser.add_argument("--force", action="store_true")

    def handle(self, *args, **options):
        raise CommandError(
            "backfill_esim_qr_image is disabled: eSIM QR image files must not be written "
            "(CTO Directive 28 Nov 2026, R1/U3)."
        )
