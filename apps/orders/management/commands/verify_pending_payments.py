"""Safety net for checkout payments the Stripe webhook missed (U4/G1).

Since CTO directive v1.3 the browser can no longer mark an order paid; only
the signed Stripe webhook does. If a webhook is late or lost, this command
asks Stripe about each recent unpaid checkout's OWN pinned payment and runs
the same checks (`payment_verification.confirm_paid`). Orders whose payment
does not check out are left unpaid, with the reason on the order.

Only checkouts created in the last --days (default 3) and older than two
minutes are looked at, oldest first, at most --limit per run. Safe to run as
often as you like, e.g. with cron every 5 minutes:

    */5 * * * * cd /var/www/zoiko-mobile-uk-backend/app && venv/bin/python manage.py verify_pending_payments

Options:
    --dry-run   list what would be checked, change nothing
"""

from datetime import timedelta

from django.core.management.base import BaseCommand
from django.utils import timezone

from apps.orders import payment_verification
from apps.orders.models import CheckoutPayment

GRACE = timedelta(minutes=2)  # give the webhook time to arrive first


class Command(BaseCommand):
    help = "Check unpaid recent checkouts with Stripe and complete the ones that are really paid."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true")
        parser.add_argument("--days", type=int, default=3)
        parser.add_argument("--limit", type=int, default=200)

    def handle(self, *args, **opts):
        now = timezone.now()
        pending = (
            CheckoutPayment.objects
            .filter(
                status=CheckoutPayment.STATUS_PENDING,
                processed=False,
                created_at__gte=now - timedelta(days=opts["days"]),
                created_at__lte=now - GRACE,
            )
            .exclude(stripe_payment_intent_id="")
            .order_by("created_at")[: opts["limit"]]
        )
        pending = list(pending)
        if not pending:
            self.stdout.write("Nothing to do.")
            return

        if opts["dry_run"]:
            for p in pending:
                self.stdout.write(f"[dry-run] would check {p.order_ref} with Stripe")
            return

        results = {}
        for p in pending:
            try:
                verdict = payment_verification.confirm_paid(p.pk, source="safety-job")
                outcome = "paid" if verdict.ok else verdict.code
            except payment_verification.StripeUnavailable as exc:
                outcome = "stripe_unavailable"
                self.stderr.write(f"{p.order_ref}: Stripe unavailable ({exc})")
            except Exception as exc:  # one bad order must not stop the rest
                outcome = "error"
                self.stderr.write(self.style.ERROR(f"{p.order_ref}: {type(exc).__name__}: {exc}"))
            results[outcome] = results.get(outcome, 0) + 1
            if outcome == "paid":
                self.stdout.write(self.style.SUCCESS(f"{p.order_ref}: paid"))

        summary = " ".join(f"{k}={v}" for k, v in sorted(results.items()))
        self.stdout.write(f"Done. {summary}")
