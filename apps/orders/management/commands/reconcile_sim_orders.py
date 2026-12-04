"""Safety net for activating the SIMs of paid website checkouts.

Normally the SIMs are activated right after payment
(apps/orders/sim_fulfilment.py). This command catches what that missed:

* pending    — paid, but activation never started (e.g. the server restarted
               straight after payment): activate now;
* failed     — nothing was activated last time (e.g. no stock, Transatel
               down): try again, up to MAX_ATTEMPTS, a few minutes apart;
* processing — started but never finished: marked "needs review" and the team
               is emailed, because a SIM may or may not have been activated;
* held       — paid while the purchase supplier-write switch was off: run once
               the switch is on (U4/G4). Every run re-checks the payment with
               Stripe first (U4/G1).

Only payments the new code marked are touched; older orders are never
activated automatically. Safe to run as often as you like — schedule it every
few minutes, e.g. with cron:

    */5 * * * * cd /var/www/zoiko-mobile-uk-backend/app && venv/bin/python manage.py reconcile_sim_orders

Options:
    --dry-run   list what would happen, change nothing
"""

from django.core.management.base import BaseCommand

from apps.orders import sim_fulfilment


class Command(BaseCommand):
    help = "Activate, retry or flag SIM orders of paid website checkouts."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true")

    def handle(self, *args, **opts):
        to_run, stale = sim_fulfilment.due_payments()

        if not to_run and not stale:
            self.stdout.write("Nothing to do.")
            return

        if opts["dry_run"]:
            for p in to_run:
                self.stdout.write(f"[dry-run] would activate {p.order_ref} (status {p.sim_status}, attempts {p.sim_attempts})")
            for p in stale:
                self.stdout.write(f"[dry-run] would flag {p.order_ref} for review (stuck in processing)")
            return

        results = {}
        for p in stale:
            if sim_fulfilment.mark_stale(p):
                results["needs_review"] = results.get("needs_review", 0) + 1
                self.stdout.write(self.style.WARNING(f"{p.order_ref}: stuck in processing -> needs review"))

        for p in to_run:
            try:
                outcome = sim_fulfilment.fulfil_payment(p.pk)
            except Exception as exc:  # one bad order must not stop the rest
                outcome = "error"
                self.stderr.write(self.style.ERROR(f"{p.order_ref}: {type(exc).__name__}: {exc}"))
            results[outcome] = results.get(outcome, 0) + 1
            line = f"{p.order_ref}: {outcome}"
            self.stdout.write(self.style.SUCCESS(line) if outcome == "done" else line)

        summary = " ".join(f"{k}={v}" for k, v in sorted(results.items()))
        self.stdout.write(f"Done. {summary}")
