"""Two-person release of a refunded order's line slots (CTO Addendum V1.4 §6.3, §04)."""

from unittest import mock

from django.contrib.auth.models import Group, User
from django.core import mail
from django.test import TestCase, override_settings

from apps.add_line.models import CapacityHold, Line, LineEvent
from apps.add_line.services import capacity
from apps.orders import payment_verification, sim_fulfilment, slot_release
from apps.orders.models import CheckoutPayment, LineSlotRelease
from apps.orders.test_sim_fulfilment import paid_payment, plan_line, stripe_intent_for
from apps.sims.models import Sim

FINANCE = "Line slot release: Finance"
OPERATIONS = "Line slot release: Operations"

OK = slot_release.OperationsConfirmation(
    no_line_active=True, no_supplier_command=True, order_on_hold=True,
    supplier_check_reference="AUR-123", note="checked Auriga",
)


def staff(name, *groups, superuser=False):
    user = User.objects.create_user(name, f"{name}@zoiko.test", "pw", is_staff=True, is_superuser=superuser)
    for group in groups:
        user.groups.add(Group.objects.get(name=group))
    return User.objects.get(pk=user.pk)  # fresh permission cache


@override_settings(STRIPE_SECRET_KEY="sk_test_dummy")
class Base(TestCase):
    def setUp(self):
        self.buyer = User.objects.create_user("buyer", "buyer@example.com", "pw")
        self.finance = staff("fin", FINANCE)
        self.ops = staff("ops", OPERATIONS)
        self.refunds = {}
        for target, effect in (("retrieve_intent", stripe_intent_for), ("retrieve_refund", self.stripe_refund)):
            patcher = mock.patch(f"apps.orders.payment_verification.{target}", side_effect=effect)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.payment = self.held_order()

    def held_order(self, quantity=2, **extra):
        """A paid order held by the five-line check: slots reserved, nothing activated."""
        fields = {"user": self.buyer, "sim_status": CheckoutPayment.SIM_REVIEW,
                  "cart": [plan_line(quantity=quantity)], **extra}
        payment = paid_payment(**fields)
        capacity.reserve_for_checkout(self.buyer, quantity, payment.order_ref)
        capacity.mark_checkout_paid(payment.order_ref)
        return payment

    def refund(self, payment, refund_id="re_1", **override):
        self.refunds[refund_id] = {
            "id": refund_id, "object": "refund", "payment_intent": payment.stripe_payment_intent_id,
            "charge": "ch_1", "status": "succeeded", "amount": payment.amount_pence,
            "currency": payment.currency, **override,
        }
        return refund_id

    def stripe_refund(self, refund_id):
        if refund_id not in self.refunds:
            raise payment_verification.StripeUnavailable("InvalidRequestError")
        return self.refunds[refund_id]

    def held(self, payment=None):
        return capacity.checkout_holds((payment or self.payment).order_ref).count()

    def start(self, payment=None, user=None, refund_id=None):
        payment = payment or self.payment
        return slot_release.finance_verify(user or self.finance, payment.order_ref,
                                           refund_id or self.refund(payment), "refunded at customer's request")

    def refused(self, call, code):
        with self.assertRaises(slot_release.ReleaseRefused) as ctx:
            call()
        self.assertEqual(ctx.exception.code, code, ctx.exception.message)
        return ctx.exception

    def events(self, kind):
        return LineEvent.objects.filter(kind=kind)


class HappyPathTests(Base):
    def test_finance_then_operations_releases_the_slots_and_closes_the_order(self):
        record = self.start()
        self.assertEqual(record.status, LineSlotRelease.Status.AWAITING_OPERATIONS)
        self.assertEqual((record.slots_held, record.charge_id, record.refund_amount_pence), (2, "ch_1", 1499))
        self.assertEqual(self.held(), 2)  # nothing released by Finance alone

        record = slot_release.operations_release(self.ops, record.pk, OK)

        self.assertEqual(record.status, LineSlotRelease.Status.RELEASED)
        self.assertEqual(record.slots_released, 2)
        self.assertEqual((record.finance_by, record.operations_by), (self.finance, self.ops))
        self.assertEqual(record.supplier_check_reference, "AUR-123")
        self.assertEqual(self.held(), 0)
        self.assertEqual(capacity.get_usage(self.buyer).used, 0)
        reasons = set(CapacityHold.objects.filter(checkout_reference=self.payment.order_ref)
                      .values_list("release_reason", flat=True))
        self.assertEqual(reasons, {f"refund_release_{record.pk}"})

        self.payment.refresh_from_db()
        self.assertEqual(self.payment.sim_status, CheckoutPayment.SIM_MANUAL)
        self.assertIn("Do not activate", self.payment.sim_last_error)
        self.assertEqual(self.events(slot_release.FINANCE_VERIFIED).get().actor, self.finance)
        released = self.events(slot_release.RELEASED).get()
        self.assertEqual((released.actor, released.detail["slots_released"]), (self.ops, 2))

    def test_a_released_order_is_never_activated_afterwards(self):
        slot_release.operations_release(self.ops, self.start().pk, OK)
        with mock.patch("apps.sims.supplier_switch.writes_allowed", return_value=True):
            self.assertEqual(sim_fulfilment.fulfil_payment(self.payment.pk), "skipped")

    def test_order_refused_by_the_payment_check_is_closed_as_failed(self):
        payment = self.held_order(status=CheckoutPayment.STATUS_PENDING, sim_status=CheckoutPayment.SIM_NONE,
                                  payment_check_error="REFUNDED: The charge has been refunded")
        slot_release.operations_release(self.ops, self.start(payment).pk, OK)
        payment.refresh_from_db()
        self.assertEqual(payment.status, CheckoutPayment.STATUS_FAILED)
        self.assertEqual(self.held(payment), 0)


class TwoPeopleTests(Base):
    def test_the_same_person_cannot_do_both_steps(self):
        both = staff("both", FINANCE, OPERATIONS)
        record = self.start(user=both)
        self.refused(lambda: slot_release.operations_release(both, record.pk, OK), "SAME_PERSON")
        self.assertEqual(self.held(), 2)
        self.assertEqual(self.events(slot_release.REFUSED).get().detail["code"], "SAME_PERSON")

    def test_a_superuser_still_cannot_do_both_steps(self):
        boss = staff("boss", superuser=True)
        record = self.start(user=boss)
        self.refused(lambda: slot_release.operations_release(boss, record.pk, OK), "SAME_PERSON")

    def test_each_step_needs_its_own_permission(self):
        self.refused(lambda: self.start(user=self.ops), "NOT_AUTHORISED")
        record = self.start()
        self.refused(lambda: slot_release.operations_release(self.finance, record.pk, OK), "NOT_AUTHORISED")
        clerk = staff("clerk")
        self.refused(lambda: slot_release.operations_release(clerk, record.pk, OK), "NOT_AUTHORISED")
        self.assertEqual(self.held(), 2)

    def test_non_staff_with_the_permission_is_refused(self):
        user = staff("former", FINANCE)
        user.is_staff = False
        user.save()
        self.refused(lambda: self.start(user=user), "NOT_AUTHORISED")

    def test_operations_must_confirm_every_check_with_a_reference(self):
        record = self.start()
        for missing in ("no_line_active", "no_supplier_command", "order_on_hold", "supplier_check_reference"):
            value = "" if missing == "supplier_check_reference" else False
            partial = slot_release.OperationsConfirmation(**{**OK.__dict__, missing: value})
            self.refused(lambda: slot_release.operations_release(self.ops, record.pk, partial), "NOT_CONFIRMED")
        self.assertEqual(self.held(), 2)


class FinanceCheckTests(Base):
    def assert_not_verified(self, **override):
        refund_id = self.refund(self.payment, **override)
        self.refused(lambda: self.start(refund_id=refund_id), "REFUND_NOT_VERIFIED")
        self.assertFalse(LineSlotRelease.objects.exists())

    def test_refund_of_another_payment_is_refused(self):
        self.assert_not_verified(payment_intent="pi_someone_else")

    def test_partial_refund_is_refused(self):
        self.assert_not_verified(amount=1000)

    def test_refund_not_succeeded_is_refused(self):
        for status in ("pending", "failed", "requires_action", "canceled"):
            with self.subTest(status=status):
                self.assert_not_verified(status=status)

    def test_refund_in_another_currency_is_refused(self):
        self.assert_not_verified(currency="eur")

    def test_expanded_payment_intent_is_understood(self):
        refund_id = self.refund(self.payment, payment_intent={"id": self.payment.stripe_payment_intent_id})
        self.assertEqual(self.start(refund_id=refund_id).status, LineSlotRelease.Status.AWAITING_OPERATIONS)

    def test_stripe_unreachable_changes_nothing(self):
        self.refused(lambda: self.start(refund_id="re_unknown"), "STRIPE_UNAVAILABLE")
        self.assertFalse(LineSlotRelease.objects.exists())
        self.assertEqual(self.held(), 2)

    def test_not_a_refund_id(self):
        self.refused(lambda: self.start(refund_id="pi_123"), "REFUND_ID_INVALID")

    def test_unknown_order(self):
        self.refused(lambda: slot_release.finance_verify(self.finance, "CHK-NOPE", "re_1"), "ORDER_NOT_FOUND")

    def test_order_without_held_slots(self):
        payment = paid_payment(user=self.buyer)
        self.refused(lambda: self.start(payment), "NOTHING_HELD")

    def test_only_one_release_per_order(self):
        self.start()
        self.refused(lambda: self.start(refund_id=self.refund(self.payment, "re_2")), "ALREADY_STARTED")

    def test_refusals_are_audited(self):
        self.assert_not_verified(amount=1)
        event = self.events(slot_release.REFUSED).get()
        self.assertEqual((event.actor, event.detail["step"], event.detail["code"]),
                         (self.finance, "finance", "REFUND_NOT_VERIFIED"))


class OperationsCheckTests(Base):
    def assert_kept(self, record, code="PROVISIONED"):
        exc = self.refused(lambda: slot_release.operations_release(self.ops, record.pk, OK), code)
        record.refresh_from_db()
        self.assertEqual(record.status, LineSlotRelease.Status.AWAITING_OPERATIONS)
        self.assertEqual(self.held(), 2)
        self.payment.refresh_from_db()
        self.assertNotEqual(self.payment.sim_status, CheckoutPayment.SIM_MANUAL)
        return exc

    def test_refund_that_failed_since_finance_checked_keeps_the_slots(self):
        record = self.start()
        self.refunds[record.refund_id]["status"] = "failed"
        self.assert_kept(record, "REFUND_NOT_VERIFIED")

    def test_activated_or_assigned_sim_keeps_the_slots(self):
        record = self.start()
        for inventory in (Sim.Inventory.RESERVED, Sim.Inventory.ACTIVATED):
            with self.subTest(inventory=inventory):
                Sim.objects.all().delete()
                Sim.objects.create(iccid="8944000000000099999", serial_number="SN9", msisdn="447000099999",
                                   type_of_sim="eUICC", order_reference=self.payment.order_ref, inventory=inventory)
                self.assertIn("SIM is assigned", self.assert_kept(record).message)

    def test_line_from_the_order_keeps_the_slots(self):
        record = self.start()
        Line.objects.create(owner=self.buyer, source=Line.Source.MAIN_CHECKOUT,
                            source_reference=self.payment.order_ref, status=Line.Status.ACTIVE)
        self.assert_kept(record)

    def test_activation_in_progress_or_done_keeps_the_slots(self):
        record = self.start()
        for status in (CheckoutPayment.SIM_PROCESSING, CheckoutPayment.SIM_DONE, CheckoutPayment.SIM_MANUAL,
                       CheckoutPayment.SIM_PENDING):
            with self.subTest(status=status):
                CheckoutPayment.objects.filter(pk=self.payment.pk).update(sim_status=status)
                self.refused(lambda: slot_release.operations_release(self.ops, record.pk, OK), "PROVISIONED")
                self.assertEqual(self.held(), 2)

    def test_release_happens_once(self):
        record = self.start()
        slot_release.operations_release(self.ops, record.pk, OK)
        other_ops = staff("ops2", OPERATIONS)
        self.refused(lambda: slot_release.operations_release(other_ops, record.pk, OK), "NOT_AWAITING")
        self.assertEqual(self.events(slot_release.RELEASED).count(), 1)

    def test_only_this_orders_held_slots_are_released(self):
        other = self.held_order(quantity=1)
        Line.objects.create(owner=self.buyer, status=Line.Status.ACTIVE)
        slot_release.operations_release(self.ops, self.start().pk, OK)
        self.assertEqual(self.held(other), 1)
        self.assertEqual(capacity.get_usage(self.buyer).used, 2)  # one line + the other order


class EscalationTests(Base):
    def test_escalation_keeps_the_slots_and_alerts_the_team(self):
        record = self.start()
        mail.outbox.clear()
        with self.captureOnCommitCallbacks(execute=True):
            record = slot_release.escalate(self.ops, record.pk, "Auriga shows a pending order")
        self.assertEqual(record.status, LineSlotRelease.Status.ESCALATED)
        self.assertEqual(self.held(), 2)
        alerts = [m for m in mail.outbox if "escalated" in m.subject]
        self.assertEqual(len(alerts), 1)
        self.assertNotIn("buyer@example.com", alerts[0].body)
        self.assertEqual(self.events(slot_release.ESCALATED).get().actor, self.ops)
        # Once the case is clear Finance can start again.
        self.assertEqual(self.start(refund_id=self.refund(self.payment, "re_2")).status,
                         LineSlotRelease.Status.AWAITING_OPERATIONS)

    def test_escalation_needs_a_reason_and_a_role(self):
        record = self.start()
        self.refused(lambda: slot_release.escalate(self.ops, record.pk, " "), "NOTE_REQUIRED")
        self.refused(lambda: slot_release.escalate(staff("clerk"), record.pk, "why"), "NOT_AUTHORISED")

    def test_a_released_order_cannot_be_escalated(self):
        record = self.start()
        slot_release.operations_release(self.ops, record.pk, OK)
        self.refused(lambda: slot_release.escalate(self.finance, record.pk, "late"), "NOT_AWAITING")


class RolesTests(TestCase):
    def test_roles_hold_only_their_own_step(self):
        def perms(name):
            return set(Group.objects.get(name=name).permissions.values_list("codename", flat=True))

        self.assertIn("verify_slot_release_refund", perms(FINANCE))
        self.assertNotIn("confirm_slot_release_operations", perms(FINANCE))
        self.assertIn("confirm_slot_release_operations", perms(OPERATIONS))
        self.assertNotIn("verify_slot_release_refund", perms(OPERATIONS))


class AdminTests(Base):
    URL = "/admin/orders/lineslotrelease/"

    def test_finance_and_operations_through_the_admin(self):
        self.client.force_login(self.finance)
        response = self.client.post(f"{self.URL}add/", {
            "order_ref": self.payment.order_ref, "refund_id": self.refund(self.payment), "finance_note": "ok",
        })
        self.assertEqual(response.status_code, 302, getattr(response, "context", None)
                         and response.context["adminform"].form.errors)
        record = LineSlotRelease.objects.get()

        self.client.force_login(self.ops)
        response = self.client.post(f"{self.URL}{record.pk}/change/", {
            "decision": "release", "no_line_active": "on", "no_supplier_command": "on", "order_on_hold": "on",
            "supplier_check_reference": "AUR-9", "note": "",
        })
        self.assertEqual(response.status_code, 302)
        record.refresh_from_db()
        self.assertEqual(record.status, LineSlotRelease.Status.RELEASED)
        self.assertEqual(self.held(), 0)

    def test_refusal_is_shown_on_the_form_and_nothing_is_saved(self):
        self.client.force_login(self.finance)
        response = self.client.post(f"{self.URL}add/", {
            "order_ref": self.payment.order_ref, "refund_id": self.refund(self.payment, amount=5),
        })
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Only a full refund")
        self.assertFalse(LineSlotRelease.objects.exists())

    def test_operations_cannot_start_a_release(self):
        self.client.force_login(self.ops)
        self.assertEqual(self.client.get(f"{self.URL}add/").status_code, 403)

    def test_capacity_holds_can_no_longer_be_released_by_hand(self):
        admin_user = staff("admin", superuser=True)
        self.client.force_login(admin_user)
        hold = CapacityHold.objects.filter(checkout_reference=self.payment.order_ref).first()
        response = self.client.post(f"/admin/add_line/capacityhold/{hold.pk}/change/", {"status": "released"})
        self.assertEqual(response.status_code, 403)
        response = self.client.post("/admin/add_line/capacityhold/", {
            "action": "release_selected", "_selected_action": [hold.pk],
        })
        hold.refresh_from_db()
        self.assertEqual(hold.status, CapacityHold.Status.HELD)
