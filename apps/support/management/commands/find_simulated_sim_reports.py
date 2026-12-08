"""Find customers who may have seen a FAKE "line secured" / replacement result.

CT-004 CTO Final Clarification V1.2 §3: Security/CX must find customers who
were told their line was "secured" by the simulated frontend flow.

The frontend's Replace SIM page tried to log a support ticket each time
(app/services/simReplacementApi.ts):

* lost/stolen  -> category "security",        subject "URGENT: Stolen/Lost SIM Report - Line …"
* replacement  -> category "sim_replacement", subject "SIM Replacement Requested: Line …"

Limits of this search (say so when reporting the result):

* Those requests sent `Authorization: Bearer <token>`, but this API only
  accepts `Token <token>`, so they were most likely refused (401) and never
  saved. An empty result does NOT mean no customer saw the fake message.
* The SIM & eSIM "Report lost or stolen" pop-up never sent anything at all.
* Customers who were affected but left no ticket can only be found in the
  web server's access logs (refused POST /api/support/tickets/) or the
  frontend's analytics: that is a DevOps task.

Read-only: changes nothing. Contact details are left out unless
--include-contact is given, and the output then holds personal data.

    python manage.py find_simulated_sim_reports
    python manage.py find_simulated_sim_reports --since 2026-10-01 --csv reports.csv --include-contact
"""

import csv
from datetime import date, datetime, time

from django.core.management.base import BaseCommand, CommandError
from django.db.models import Q
from django.utils import timezone

from apps.support.models import SupportTicket

LOSS_SUBJECT = "Stolen/Lost SIM Report"
REPLACEMENT_SUBJECT = "SIM Replacement Requested"


def matching_tickets(since=None):
    """Tickets written by the simulated Replace SIM flow, oldest first."""
    query = (
        Q(category="security", subject__icontains=LOSS_SUBJECT)
        | Q(category="sim_replacement")
        | Q(subject__icontains=LOSS_SUBJECT)
        | Q(subject__icontains=REPLACEMENT_SUBJECT)
    )
    tickets = SupportTicket.objects.filter(query).select_related("user").order_by("created_at")
    if since is not None:
        tickets = tickets.filter(created_at__gte=since)
    return tickets


def kind_of(ticket) -> str:
    return "lost_or_stolen" if LOSS_SUBJECT.lower() in ticket.subject.lower() else "replacement"


class Command(BaseCommand):
    help = "List support tickets left by the simulated Replace SIM / lost-or-stolen flow (read-only)."

    def add_arguments(self, parser):
        parser.add_argument("--since", help="Only tickets created on or after this date (YYYY-MM-DD).")
        parser.add_argument("--csv", dest="csv_path", help="Also write the rows to this CSV file.")
        parser.add_argument("--include-contact", action="store_true",
                            help="Include the customer's email address (personal data: handle accordingly).")

    def handle(self, *args, since=None, csv_path=None, include_contact=False, **options):
        since_at = None
        if since:
            try:
                since_at = timezone.make_aware(datetime.combine(date.fromisoformat(since), time.min))
            except ValueError as exc:
                raise CommandError("--since must be a date like 2026-10-01") from exc

        header = ["ticket_id", "created_at", "kind", "status", "user_id", "subject"]
        if include_contact:
            header.insert(5, "email")

        rows = []
        for ticket in matching_tickets(since_at):
            row = [ticket.id, timezone.localtime(ticket.created_at).strftime("%Y-%m-%d %H:%M"),
                   kind_of(ticket), ticket.status, ticket.user_id, ticket.subject[:120]]
            if include_contact:
                row.insert(5, ticket.user.email)
            rows.append(row)

        losses = sum(1 for r in rows if r[2] == "lost_or_stolen")
        self.stdout.write(f"Tickets found: {len(rows)} (lost/stolen: {losses}, replacement: {len(rows) - losses}); "
                          f"customers: {len({r[4] for r in rows})}")
        for row in rows:
            self.stdout.write("  " + " | ".join(str(v) for v in row))

        if csv_path:
            with open(csv_path, "w", newline="", encoding="utf-8") as handle_:
                writer = csv.writer(handle_)
                writer.writerow(header)
                writer.writerows(rows)
            self.stdout.write(f"Written to {csv_path}")

        self.stdout.write(self.style.WARNING(
            "An empty or short list does NOT prove no customer saw a fake 'secured' message: the frontend sent "
            "these tickets with the wrong login header (most were probably refused) and the SIM & eSIM pop-up "
            "sent nothing. Ask DevOps to check the server access logs for refused POST /api/support/tickets/."
        ))
