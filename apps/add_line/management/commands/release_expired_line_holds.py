"""Close abandoned add-line checkouts and release their slot holds.

Run periodically (cron / Celery beat), e.g. every 5 minutes:

    */5 * * * *  python manage.py release_expired_line_holds

Unpaid orders past their hold have their Stripe PaymentIntent cancelled and
their SIM returned to stock. Paid holds (no expiry) are never touched.

Website-checkout slots (five-line limit) that lapsed unpaid are released only
once Stripe confirms the payment was cancelled; anything paid, processing or
unclear is left alone (apps/orders/line_cap.py).

Accounts holding more lines than their limit are reported to Operations once
(again only if the count rises); nothing on the account is changed.
"""

from django.core.management.base import BaseCommand

from apps.add_line.services import capacity, checkout


class Command(BaseCommand):
    help = "Close abandoned add-line checkouts and release expired capacity holds."

    def handle(self, *args, **options):
        from apps.orders import line_cap

        closed = checkout.expire_abandoned()
        released = capacity.release_expired()
        website = line_cap.release_finished_checkouts()
        over = capacity.flag_over_limit_accounts()
        self.stdout.write(self.style.SUCCESS(
            f"Closed {closed} abandoned checkout(s); released {released} expired line hold(s); "
            f"released {website} website checkout slot(s); flagged {over} account(s) over the line limit."
        ))
