"""Lost / stolen bar under real concurrency (CT-004 Engineering Handoff QA-03, gap G7).

Several database connections start at the same moment (threads held at a
barrier) to check that:

  * simultaneous reports on one line open exactly one incident;
  * with a routine lock held and a SIM swap command already sent, the report
    still wins priority, freezes the line and creates no extra command;
  * two Network Ops people recording the same bar create one bar command;
  * two simultaneous confirmations make it BARRED once.

They need PostgreSQL (row locks, one connection per thread) and are skipped
on SQLite. Run with:

    python manage.py test apps.sim_change.tests.test_incident_concurrency
"""

import threading
from unittest import mock, skipUnless

from django.contrib.auth.models import Permission, User
from django.db import close_old_connections, connection, connections, transaction
from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from apps.sim_change.models import (
    IncidentCommand, LineOperationLock, LineSecurityIncident, ProviderCommand,
)
from apps.sim_change.services import incidents, line_lock
from apps.sim_change.services.supplier import LineRead
from apps.sim_change.services.transitions import open_case

from .helpers import TEST_KEYS, S, Staff, make_line, to_stock_reserved, to_swap_in_progress

I = LineSecurityIncident.Status
ROUNDS = 3


def race(*jobs):
    """Run every job in its own thread and connection, all released at once.
    Returns each job's result (or the exception it raised)."""
    barrier = threading.Barrier(len(jobs))
    results = [None] * len(jobs)

    def run(i, job):
        try:
            close_old_connections()
            connection.ensure_connection()
            barrier.wait(timeout=30)
            results[i] = job()
        except Exception as exc:  # recorded, checked by the test
            results[i] = exc
        finally:
            connections.close_all()

    threads = [threading.Thread(target=run, args=(i, job)) for i, job in enumerate(jobs)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert not any(t.is_alive() for t in threads), "a thread did not finish (deadlock?)"
    return results


def staff(name, *codenames):
    user = User.objects.create_user(name, f"{name}@example.com", "pw", is_staff=True)
    user.user_permissions.add(*Permission.objects.filter(content_type__app_label="sim_change",
                                                         codename__in=codenames))
    return User.objects.get(pk=user.pk)


@skipUnless(connection.vendor == "postgresql", "needs PostgreSQL (row locks across connections)")
@TEST_KEYS
@override_settings(SIM_SECURITY_SELF_REPORT_ENABLED=True)
class IncidentConcurrencyTests(TransactionTestCase):
    serialized_rollback = False

    def setUp(self):
        for target in ("core.notify.notify_team_of_security_incident",
                       "core.notify.notify_security_of_unusual_session"):
            patcher = mock.patch(target)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.agents = [staff(f"sec{n}", "report_security_incident") for n in range(3)]
        self.ops = [staff(f"ops{n}", "execute_bar") for n in range(2)]
        self.n = 0

    def fresh_line(self):
        self.n += 1
        owner = User.objects.create_user(f"owner{self.n}", f"owner{self.n}@example.com", "pw")
        return owner, make_line(owner, msisdn=f"4477009{self.n:05d}")

    def unexpected(self, results, allowed=()):
        return [r for r in results if isinstance(r, Exception)
                and not (isinstance(r, incidents.IncidentError) and r.code in allowed)]

    def test_simultaneous_reports_open_one_incident(self):
        for _ in range(ROUNDS):
            owner, line = self.fresh_line()
            jobs = [lambda a=a: incidents.report(line, reported_by=a, reason="stolen", channel="assisted")
                    for a in self.agents]
            jobs.append(lambda: incidents.report(line, reported_by=owner, reason="lost", channel="self_service"))
            results = race(*jobs)
            self.assertEqual(self.unexpected(results), [])
            self.assertEqual(LineSecurityIncident.objects.filter(line=line).count(), 1)
            self.assertEqual(sum(1 for _, created in results if created), 1)
            self.assertEqual(len({incident.pk for incident, _ in results}), 1)
            incident = LineSecurityIncident.objects.get(line=line)
            self.assertEqual(incident.events.filter(kind="reported").count(), 1)
            self.assertFalse(incident.commands.exists())  # G9: no command at REPORTED

    def test_report_wins_over_a_routine_lock_and_an_in_flight_swap(self):
        people = Staff()
        for _ in range(ROUNDS):
            owner, line = self.fresh_line()
            case = open_case(owner=owner, line=line, to_type="esim")
            case = to_swap_in_progress(to_stock_reserved(case, people), people)
            self.assertEqual(case.status, S.SWAP_IN_PROGRESS)
            provider_commands = ProviderCommand.objects.filter(case__line=line).count()

            def routine_change():
                with transaction.atomic():
                    return line_lock.acquire(line, LineOperationLock.Operation.PLAN_CHANGE, f"PC-{line.pk}")

            results = race(
                lambda: incidents.report(line, reported_by=self.agents[0], reason="stolen", channel="assisted"),
                lambda: incidents.report(line, reported_by=self.agents[1], reason="stolen", channel="assisted"),
                routine_change,
            )
            # The routine change either lost the race to the freeze or was already refused by the SIM case's lock.
            refused = [r for r in results if isinstance(r, line_lock.LineBusy)]
            self.assertEqual([r for r in results if isinstance(r, Exception) and r not in refused], [])
            incident = LineSecurityIncident.objects.get(line=line)
            self.assertEqual(incident.status, I.REPORTED)
            self.assertTrue(incident.freezes_line)
            self.assertTrue(incident.events.filter(kind="preempt_alerted").exists())
            # No double commands: the sent swap is untouched, no bar command yet.
            self.assertEqual(ProviderCommand.objects.filter(case__line=line).count(), provider_commands)
            self.assertFalse(IncidentCommand.objects.filter(incident=incident).exists())
            case.refresh_from_db()
            self.assertEqual(case.status, S.SWAP_IN_PROGRESS)  # at the network: reconciled, not moved
            # Nothing else can start on the line now.
            with transaction.atomic(), self.assertRaises(line_lock.LineBusy) as ctx:
                line_lock.acquire(line, LineOperationLock.Operation.PLAN_CHANGE, "PC-late")
            self.assertEqual(ctx.exception.code, "LINE_SECURITY_HOLD")

    def test_two_ops_recording_the_same_bar_create_one_command(self):
        for _ in range(ROUNDS):
            _, line = self.fresh_line()
            incident, _ = incidents.report(line, reported_by=self.agents[0], reason="stolen", channel="assisted")
            results = race(*[
                lambda o=o: incidents.record_bar_execution(incident, executor=o, ticket_reference=f"OPS-{o.pk}",
                                                           status_before_bar="active")
                for o in self.ops
            ])
            self.assertEqual(self.unexpected(results, allowed=("NO_BAR_PENDING",)), [])
            self.assertEqual(sum(1 for r in results if not isinstance(r, Exception)), 1)
            self.assertEqual(IncidentCommand.objects.filter(incident=incident).count(), 1)
            incident.refresh_from_db()
            self.assertEqual(incident.status, I.BAR_PENDING)

    def test_two_confirmations_make_it_barred_once(self):
        for _ in range(ROUNDS):
            _, line = self.fresh_line()
            incident, _ = incidents.report(line, reported_by=self.agents[0], reason="stolen", channel="assisted")
            incidents.record_bar_execution(incident, executor=self.ops[0], ticket_reference="OPS-1",
                                           status_before_bar="active")

            def confirm():
                read = LineRead(ok=True, supplier_status="Suspended", active=False, msisdn_matches=True,
                                read_at=timezone.now(), correlation_id="rd", sim_id=line.sim_id)
                return incidents.confirm_bar(incident, read=read)

            results = race(confirm, confirm)
            self.assertEqual(self.unexpected(results, allowed=("NO_BAR_TO_CONFIRM",)), [])
            incident.refresh_from_db()
            self.assertEqual(incident.status, I.BARRED)
            self.assertEqual(incident.events.filter(kind="bar_confirmed").count(), 1)
            self.assertEqual(IncidentCommand.objects.filter(incident=incident).count(), 1)
