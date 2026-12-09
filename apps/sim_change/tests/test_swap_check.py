"""Lost / stolen swap: the new SIM's state at swap time (CT-004 G10).

Realistic supplier statuses through the whole journey: report → bar →
replacement → supplier read → cutover → SWAPPED. Under option A the new SIM
comes up barred; that must complete the swap quietly. Active must complete
it and alert; unknown must not complete it.
"""

from datetime import timedelta
from unittest import mock

from django.utils import timezone

from apps.sim_change.models import IncidentSupplierRead, LineSecurityIncident, SwapSimStock
from apps.sim_change.services import incidents, line_lock, reconcile, supplier
from apps.sim_change.services.transitions import open_case
from apps.sims.models import Sim

from .helpers import S, Staff, make_line, to_stock_reserved, to_swap_in_progress
from .test_incidents import IncidentTestBase
from .test_reconcile import NOT_FOUND, FakeService, NUMBER

I = LineSecurityIncident.Status
NS = LineSecurityIncident.NewSimState
NEW_SIM_ALERT = "core.notify.notify_security_of_new_sim_state"


class NewSimStateTests(IncidentTestBase):
    def test_states(self):
        for status, missing, expected in (
            ("Suspended", False, "barred"), ("BARRED", False, "barred"), ("Active", False, "active"),
            ("activated", False, "active"), ("Available", False, "unknown"), ("", False, "unknown"),
            ("Suspended", True, "unknown"),
        ):
            self.assertEqual(supplier.new_sim_state(status, missing), expected, (status, missing))


class SwapCheckBase(IncidentTestBase):
    def setUp(self):
        super().setUp()
        patcher = mock.patch(NEW_SIM_ALERT)
        self.new_sim_alert = patcher.start()
        self.addCleanup(patcher.stop)
        self.line = make_line(self.owner, esim=True, msisdn=NUMBER)
        Sim.objects.filter(pk=self.line.sim_id).update(msisdn=NUMBER)
        self.line.refresh_from_db()
        self.staff = Staff()

    def swapping(self, kind="REPLACEMENT", reason="stolen", line=None, to_type="esim"):
        case = open_case(owner=self.owner, line=line or self.line, to_type=to_type, kind=kind, reason=reason)
        case = to_stock_reserved(case, self.staff)
        Sim.objects.filter(pk=case.new_sim_id).update(inventory_purpose="swap", inventory=Sim.Inventory.RESERVED)
        SwapSimStock.objects.update_or_create(
            sim=case.new_sim, defaults=dict(sim_format="esim", source="t", status="RESERVED", reserved_case=case))
        return to_swap_in_progress(case, self.staff)

    def read(self, case, new_status, old=None):
        reads = {case.new_sim.iccid: {"status": new_status, "msisdn": NUMBER},
                 case.old_sim.iccid: old if old is not None else NOT_FOUND}
        return mock.patch("apps.sim_change.services.supplier.get_service", return_value=FakeService(reads))

    def check(self, case, new_status, **kw):
        with self.read(case, new_status, **kw), self.captureOnCommitCallbacks(execute=True):
            return reconcile.check_case(case)


class BarredNewSimTests(SwapCheckBase):
    """Option A: the bar carries over to the new SIM."""

    def test_swap_completes_quietly_and_line_stays_frozen(self):
        incident = self.barred()
        case = self.swapping()
        old_sim, new_sim = case.old_sim, case.new_sim
        with self.assertNoLogs("apps.sim_change", level="CRITICAL"):
            self.assertEqual(self.check(case, "Suspended"), "confirmed")

        case.refresh_from_db()
        self.line.refresh_from_db()
        old_sim.refresh_from_db()
        incident.refresh_from_db()
        self.assertEqual(case.status, S.SUPPLIER_BINDING_CONFIRMED)
        self.assertEqual(self.line.sim_id, new_sim.pk)
        self.assertEqual(old_sim.inventory, Sim.Inventory.RETIRED)
        self.assertEqual(incident.status, I.SWAPPED)
        self.assertEqual(incident.new_sim_state_after_swap, NS.BARRED)

        read = incident.swap_evidence
        self.assertEqual((read.purpose, read.accepted, read.problems, read.supplier_status),
                         (IncidentSupplierRead.Purpose.SWAP, True, [], "Suspended"))
        self.assertTrue(incident.events.filter(kind="replacement_bound", detail__new_sim_state="barred").exists())
        self.new_sim_alert.assert_not_called()
        self.assertIsNotNone(line_lock.security_hold(self.line))
        self.assertFalse(incidents.may_restore(self.line))

    def test_explicit_barred_status_also_accepted(self):
        incident = self.barred()
        case = self.swapping()
        self.assertEqual(self.check(case, "Barred"), "confirmed")
        incident.refresh_from_db()
        self.assertEqual(incident.new_sim_state_after_swap, NS.BARRED)


class ActiveNewSimTests(SwapCheckBase):
    """Option B / D: the new SIM is working after the swap."""

    def test_swap_completes_and_security_is_alerted(self):
        incident = self.barred()
        case = self.swapping()
        with self.assertLogs("apps.sim_change", level="CRITICAL"):
            self.assertEqual(self.check(case, "Active"), "confirmed")
        incident.refresh_from_db()
        self.assertEqual(incident.status, I.SWAPPED)  # still frozen
        self.assertEqual(incident.new_sim_state_after_swap, NS.ACTIVE)
        read = incident.swap_evidence
        self.assertEqual((read.accepted, read.problems), (False, ["NEW_SIM_ACTIVE"]))
        self.new_sim_alert.assert_called_once_with(
            incident.reference, str(self.line.uuid), "active", "Active", read.reference)
        self.assertIsNotNone(line_lock.security_hold(self.line))


class UnknownNewSimTests(SwapCheckBase):
    def test_unknown_state_never_completes_the_swap(self):
        incident = self.barred()
        case = self.swapping()
        # Old SIM released, number on the new SIM, but its state is unclear:
        # Network Ops reconcile at once (never completed, never left pending).
        with self.assertLogs("apps.sim_change", level="CRITICAL"):
            self.assertEqual(self.check(case, "Available"), "split_brain")
        case.refresh_from_db()
        incident.refresh_from_db()
        self.assertEqual(case.status, S.RECONCILIATION_REQUIRED)
        self.assertEqual(incident.status, I.BARRED)
        self.assertEqual(self.line.sim_id, case.old_sim_id)

    def test_unknown_state_while_old_sim_still_attached_waits(self):
        incident = self.barred()
        case = self.swapping()
        not_yet = {"status": "Active", "msisdn": NUMBER}
        self.assertEqual(self.check(case, "Available", old=not_yet), "pending")
        case.__class__.objects.filter(pk=case.pk).update(supplier_submitted_at=timezone.now() - timedelta(hours=2))
        self.assertEqual(self.check(case, "Available", old=not_yet), "reconciliation")
        incident.refresh_from_db()
        self.assertEqual(incident.status, I.BARRED)

    def test_partial_cutover_still_alarms_for_lost_stolen(self):
        """Old SIM detached but the number isn't on the new SIM: a real split."""
        self.barred()
        case = self.swapping()
        reads = {case.new_sim.iccid: {"status": "Suspended", "msisdn": ""}, case.old_sim.iccid: NOT_FOUND}
        with mock.patch("apps.sim_change.services.supplier.get_service", return_value=FakeService(reads)):
            with self.assertLogs("apps.sim_change", level="CRITICAL"):
                self.assertEqual(reconcile.check_case(case), "split_brain")


class OtherSwapsUnchangedTests(SwapCheckBase):
    """Only a replacement on a BARRED line gets the new rule."""

    def type_change(self):
        line = make_line(self.owner, esim=False, msisdn="447700900555")
        Sim.objects.filter(pk=line.sim_id).update(msisdn="447700900555")
        line.refresh_from_db()
        return self.swapping(kind="TYPE_CHANGE", reason="", line=line, to_type="esim"), line

    def read_number(self, case, new_status, number):
        reads = {case.new_sim.iccid: {"status": new_status, "msisdn": number}, case.old_sim.iccid: NOT_FOUND}
        return mock.patch("apps.sim_change.services.supplier.get_service", return_value=FakeService(reads))

    def test_type_change_still_needs_the_new_sim_active(self):
        case, line = self.type_change()
        with self.read_number(case, "Suspended", line.current_msisdn),                 self.assertLogs("apps.sim_change", level="CRITICAL"):
            self.assertEqual(reconcile.check_case(case), "split_brain")
        case.refresh_from_db()
        self.assertEqual(case.status, S.RECONCILIATION_REQUIRED)
        self.assertFalse(supplier.security_replacement(case))

    def test_type_change_active_completes_as_before(self):
        case, line = self.type_change()
        with self.read_number(case, "Active", line.current_msisdn), self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(reconcile.check_case(case), "confirmed")
        self.new_sim_alert.assert_not_called()
