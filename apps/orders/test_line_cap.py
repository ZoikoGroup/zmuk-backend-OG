"""Five-line account limit at the website checkout (CTO addendum, 3 Dec 2026).

Stripe and Transatel are always faked. Covers the QA cases of section 06:
the pre-payment check (create-intent) and the recheck after payment.
"""

from datetime import timedelta
from decimal import Decimal
from io import StringIO
from types import SimpleNamespace
from unittest import mock

from django.core import mail
from django.core.management import call_command
from django.test import override_settings
from django.utils import timezone

from apps.add_line.models import CapacityHold, Line, LineCapOverride, LineEvent
from apps.add_line.services import capacity
from apps.orders import line_cap, payment_verification, sim_fulfilment
from apps.orders.models import CheckoutPayment
from apps.orders.test_sim_fulfilment import Base as FulfilBase
from apps.orders.test_sim_fulfilment import add_stock, paid_payment
from apps.orders.test_sim_fulfilment import plan_line as sim_plan_line
from apps.orders.tests import Base, User, body, plan_line, product_line
from apps.products.models import Product, ProductVariant

CAP_ON = override_settings(MAIN_CHECKOUT_LINE_CAP_ENABLED=True, MAX_CONSUMER_LINES=5, LINE_HOLD_MINUTES=30)


class CapBase(Base):
    def own(self, n, user=None):
        for _ in range(n):
            Line.objects.create(owner=user or self.user, status=Line.Status.ACTIVE)

    def basket(self, quantity, extra=None):
        cart = [plan_line(self.plan, 730, "8.00", quantity=quantity)] + (extra or [])
        total = Decimal("8.00") * quantity + sum(Decimal(str(i["price"])) * i["quantity"] for i in extra or [])
        return body(cart, f"{total:.2f}")

    def held(self, user=None):
        return CapacityHold.objects.filter(owner=user or self.user, status=CapacityHold.Status.HELD)


class SwitchTests(CapBase):
    def test_off_by_default_changes_nothing(self):
        self.own(5)
        res = self.post(self.basket(2), login=True)
        self.assertEqual(res.status_code, 200, res.content)
        self.assertFalse(CapacityHold.objects.exists())

    @CAP_ON
    def test_canary_list_limits_who_is_checked(self):
        self.own(5)
        with override_settings(MAIN_CHECKOUT_LINE_CAP_USER_IDS="999999"):
            self.assertEqual(self.post(self.basket(1), login=True).status_code, 200)
        with override_settings(MAIN_CHECKOUT_LINE_CAP_USER_IDS=str(self.user.pk)):
            self.assertEqual(self.post(self.basket(1), login=True).status_code, 409)


@CAP_ON
class BasketTests(CapBase):
    def test_four_plus_three_is_rejected_before_payment(self):
        self.own(4)
        res = self.post(self.basket(3), login=True)
        self.assertEqual(res.status_code, 409, res.content)
        data = res.json()
        self.assertEqual(data["code"], "LINE_LIMIT_EXCEEDED")
        self.assertEqual((data["limit"], data["occupied"], data["remaining"], data["requested"]), (5, 4, 1, 3))
        self.assertIn("You can add 1 more line", data["message"])
        # Nothing created, reserved or charged.
        self.assertFalse(CheckoutPayment.objects.exists())
        self.assertFalse(CapacityHold.objects.exists())
        self.stripe_create.assert_not_called()

    def test_three_plus_two_reserves_two_slots(self):
        self.own(3)
        res = self.post(self.basket(2), login=True)
        self.assertEqual(res.status_code, 200, res.content)
        payment = CheckoutPayment.objects.get()
        self.assertEqual(self.held().filter(checkout_reference=payment.order_ref).count(), 2)
        self.assertEqual(capacity.get_usage(self.user).remaining, 0)

    def test_four_plus_one_accepted_once(self):
        self.own(4)
        self.assertEqual(self.post(self.basket(1), login=True).status_code, 200)
        # A second basket while the first is still open and payable is refused
        # (Stripe says the first payment is mid-authentication, so it stays).
        with mock.patch("apps.orders.line_cap.stripe.PaymentIntent.retrieve",
                        return_value=SimpleNamespace(status="processing")):
            res = self.post(self.basket(1), login=True)
        self.assertEqual(res.status_code, 409)
        self.assertEqual(res.json()["remaining"], 0)
        self.assertIn("contact our support team", res.json()["message"])
        self.assertEqual(self.held().count(), 1)

    def test_five_existing_lines_cannot_buy_more(self):
        self.own(5)
        res = self.post(self.basket(1), login=True)
        self.assertEqual(res.status_code, 409)
        self.assertEqual(Line.objects.filter(status=Line.Status.ACTIVE).count(), 5)  # nothing removed

    def test_mixed_sim_and_phone_basket_is_rejected_as_a_whole(self):
        variant = ProductVariant.objects.create(
            product=Product.objects.create(name="Phone", slug="phone"), price=Decimal("199.00")
        )
        self.own(4)
        res = self.post(self.basket(2, extra=[product_line(variant, "199.00")]), login=True)
        self.assertEqual(res.status_code, 409)
        self.assertFalse(CheckoutPayment.objects.exists())

    def test_phone_only_basket_is_not_limited(self):
        variant = ProductVariant.objects.create(
            product=Product.objects.create(name="Phone", slug="phone"), price=Decimal("199.00")
        )
        self.own(5)
        res = self.post(body([product_line(variant, "199.00")], "199.00"), login=True)
        self.assertEqual(res.status_code, 200, res.content)
        self.assertFalse(CapacityHold.objects.exists())

    def test_pending_add_a_number_slot_counts(self):
        self.own(4)
        capacity.acquire_hold(self.user)
        self.assertEqual(self.post(self.basket(1), login=True).status_code, 409)

    def test_override_raises_the_limit(self):
        from apps.add_line.models import LineCapOverride

        LineCapOverride.objects.create(owner=self.user, max_lines=7, reason="approved exception")
        self.own(5)
        self.assertEqual(self.post(self.basket(2), login=True).status_code, 200)

    def test_guest_is_not_checked_here(self):
        res = self.post(self.basket(3))
        self.assertEqual(res.status_code, 200, res.content)
        self.assertFalse(CapacityHold.objects.exists())

    def test_counts_are_only_for_the_buyers_own_account(self):
        other = User.objects.create_user("other", "other@example.com", "pw")
        self.own(5, user=other)
        res = self.post(self.basket(5), login=True)
        self.assertEqual(res.status_code, 200, res.content)


@CAP_ON
class SlotReturnTests(CapBase):
    def test_stripe_failure_gives_the_slots_back(self):
        self.stripe_create.side_effect = RuntimeError("stripe down")
        res = self.post(self.basket(2), login=True)
        self.assertEqual(res.status_code, 502)
        self.assertFalse(self.held().exists())
        self.assertEqual(list(CapacityHold.objects.values_list("release_reason", flat=True)),
                         ["payment_not_started"] * 2)

    @override_settings(STRIPE_SECRET_KEY="")
    def test_payments_not_configured_gives_the_slots_back(self):
        res = self.post(self.basket(1), login=True)
        self.assertEqual(res.status_code, 503)
        self.assertFalse(self.held().exists())


@CAP_ON
class OtherOpenCheckoutTests(CapBase):
    """Retries and multiple tabs must never hold double slots (addendum 04)."""

    def setUp(self):
        super().setUp()
        self.own(4)
        self.assertEqual(self.post(self.basket(1), login=True).status_code, 200)
        self.first = CheckoutPayment.objects.get()
        # Every create-intent call in these tests returns a fresh intent id.
        self.stripe_create.side_effect = lambda **kw: SimpleNamespace(id="pi_new", client_secret="cs_new")

    def patch_stripe(self, status, cancel_status="canceled", cancel_error=None):
        retrieve = mock.patch("apps.orders.line_cap.stripe.PaymentIntent.retrieve",
                              return_value=SimpleNamespace(status=status))
        cancel = mock.patch("apps.orders.line_cap.stripe.PaymentIntent.cancel",
                            side_effect=cancel_error, return_value=SimpleNamespace(status=cancel_status))
        r, c = retrieve.start(), cancel.start()
        self.addCleanup(retrieve.stop)
        self.addCleanup(cancel.stop)
        return r, c

    def test_unpaid_earlier_checkout_is_cancelled_and_its_slot_reused(self):
        _, cancel = self.patch_stripe("requires_payment_method")
        res = self.post(self.basket(1), login=True)
        self.assertEqual(res.status_code, 200, res.content)
        cancel.assert_called_once_with(self.first.stripe_payment_intent_id)
        self.first.refresh_from_db()
        self.assertEqual(self.first.status, CheckoutPayment.STATUS_FAILED)
        self.assertEqual(self.held().count(), 1)  # only the new checkout's slot
        self.assertFalse(self.held().filter(checkout_reference=self.first.order_ref).exists())

    def test_processing_payment_keeps_its_slot(self):
        _, cancel = self.patch_stripe("processing")
        self.assertEqual(self.post(self.basket(1), login=True).status_code, 409)
        cancel.assert_not_called()
        self.assertTrue(self.held().filter(checkout_reference=self.first.order_ref).exists())

    def test_succeeded_payment_keeps_its_slot(self):
        _, cancel = self.patch_stripe("succeeded")
        self.assertEqual(self.post(self.basket(1), login=True).status_code, 409)
        cancel.assert_not_called()
        self.first.refresh_from_db()
        self.assertEqual(self.first.status, CheckoutPayment.STATUS_PENDING)

    def test_stripe_unreachable_keeps_the_slot(self):
        self.patch_stripe("requires_payment_method", cancel_error=RuntimeError("timeout"))
        self.assertEqual(self.post(self.basket(1), login=True).status_code, 409)
        self.assertTrue(self.held().filter(checkout_reference=self.first.order_ref).exists())

    def test_cancel_that_does_not_end_cancelled_keeps_the_slot(self):
        self.patch_stripe("requires_action", cancel_status="processing")
        self.assertEqual(self.post(self.basket(1), login=True).status_code, 409)
        self.assertTrue(self.held().filter(checkout_reference=self.first.order_ref).exists())

    def test_other_checkouts_untouched_when_there_is_room(self):
        Line.objects.filter(owner=self.user).first().delete()  # now 3 owned + 1 held
        retrieve, cancel = self.patch_stripe("requires_payment_method")
        self.assertEqual(self.post(self.basket(1), login=True).status_code, 200)
        retrieve.assert_not_called()
        cancel.assert_not_called()
        self.assertEqual(self.held().count(), 2)


@CAP_ON
@override_settings(STRIPE_SECRET_KEY="sk_test_dummy", STRIPE_CHECKOUT_WEBHOOK_SECRET="whsec_test")
class AfterPaymentTests(FulfilBase):
    """Step 3: slot recheck at commitment; no Transatel without a confirmed slot."""

    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user("buyer", "buyer@example.com", "pw")
        add_stock(3)

    def own(self, n):
        for _ in range(n):
            Line.objects.create(owner=self.user, status=Line.Status.ACTIVE)

    def reserved_payment(self, quantity=1, expired=False, **extra):
        payment = paid_payment(cart=[sim_plan_line(quantity=quantity)], user=self.user, **extra)
        capacity.reserve_for_checkout(self.user, quantity, payment.order_ref)
        if expired:
            CapacityHold.objects.filter(checkout_reference=payment.order_ref).update(
                expires_at=timezone.now() - timedelta(minutes=1)
            )
        return payment

    def live(self, ref):
        return capacity.checkout_holds(ref).filter(expires_at__isnull=True)

    def test_paid_order_keeps_its_slots_and_is_activated(self):
        self.own(3)
        payment = self.process(self.reserved_payment(quantity=2))
        self.assertEqual(payment.sim_status, CheckoutPayment.SIM_DONE)
        self.assertEqual(len(self.transatel.activations), 2)
        self.assertEqual(self.live(payment.order_ref).count(), 2)  # paid: never expire
        self.assertEqual(capacity.get_usage(self.user).remaining, 0)

    def test_stale_checkout_is_rechecked_and_retaken_when_there_is_room(self):
        self.own(3)
        payment = self.process(self.reserved_payment(expired=True))
        self.assertEqual(payment.sim_status, CheckoutPayment.SIM_DONE)
        self.assertEqual(self.live(payment.order_ref).count(), 1)
        self.assertEqual(capacity.get_usage(self.user).used, 4)

    def test_paid_but_no_slot_is_held_and_nothing_goes_to_transatel(self):
        payment = self.reserved_payment(expired=True)
        self.own(5)  # the slot was taken elsewhere while the payment page was open
        mail.outbox.clear()
        payment = self.process(payment)

        self.assertEqual(payment.status, CheckoutPayment.STATUS_PAID)
        self.assertEqual(payment.sim_status, CheckoutPayment.SIM_REVIEW)
        self.assertIn("Five-line limit", payment.sim_last_error)
        self.assertEqual(self.transatel.activations, [])
        self.assertFalse(Line.objects.filter(source=Line.Source.MAIN_CHECKOUT).exists())
        self.assertEqual(Line.objects.filter(owner=self.user).count(), 5)  # nothing removed
        self.assertTrue(LineEvent.objects.filter(kind="checkout_line_limit_hold",
                                                 detail__order_ref=payment.order_ref).exists())
        alerts = [m for m in mail.outbox if "five-line limit" in m.subject]
        self.assertEqual(len(alerts), 1)
        self.assertNotIn("buyer@example.com", alerts[0].body)  # no PII in Ops alerts
        # The retry job never activates it on its own.
        self.age(payment, hours=1)
        self.reconcile()
        self.assertEqual(self.transatel.activations, [])

    def test_after_an_approved_exception_ops_can_release_it(self):
        payment = self.reserved_payment(expired=True)
        self.own(5)
        payment = self.process(payment)
        LineCapOverride.objects.create(owner=self.user, max_lines=6, reason="approved exception")
        CheckoutPayment.objects.filter(pk=payment.pk).update(sim_status=CheckoutPayment.SIM_PENDING)
        self.age(payment, hours=1)
        self.reconcile()
        payment.refresh_from_db()
        self.assertEqual(payment.sim_status, CheckoutPayment.SIM_DONE)
        self.assertEqual(len(self.transatel.activations), 1)

    def test_ops_setting_pending_without_room_is_held_again(self):
        payment = self.reserved_payment(expired=True)
        self.own(5)
        payment = self.process(payment)
        CheckoutPayment.objects.filter(pk=payment.pk).update(sim_status=CheckoutPayment.SIM_PENDING)
        self.age(payment, hours=1)
        self.reconcile()
        payment.refresh_from_db()
        self.assertEqual(payment.sim_status, CheckoutPayment.SIM_REVIEW)
        self.assertEqual(self.transatel.activations, [])

    def test_orders_that_never_reserved_are_unchanged(self):
        self.own(5)
        guest = self.process(paid_payment(cart=[sim_plan_line()]))
        older = self.process(paid_payment(cart=[sim_plan_line()], user=self.user))
        self.assertEqual((guest.sim_status, older.sim_status), (CheckoutPayment.SIM_DONE, CheckoutPayment.SIM_DONE))

    def test_reserved_order_without_an_account_is_held(self):
        payment = paid_payment(cart=[sim_plan_line()])
        CapacityHold.objects.create(owner=self.user, checkout_reference=payment.order_ref,
                                    expires_at=timezone.now() + timedelta(minutes=5))
        payment = self.process(payment)
        self.assertEqual(payment.sim_status, CheckoutPayment.SIM_REVIEW)
        self.assertEqual(self.transatel.activations, [])

    def test_webhook_and_confirm_together_take_the_slot_once(self):
        self.own(4)
        payment = self.reserved_payment()
        self.process(payment)
        sim_fulfilment.fulfil_payment(payment.pk)  # a second caller
        self.assertEqual(len(self.transatel.activations), 1)
        self.assertEqual(capacity.get_usage(self.user).used, 5)

    def test_line_creation_hands_the_slot_to_the_line(self):
        with override_settings(MAIN_CHECKOUT_LINE_SYNC_ENABLED=True, MAIN_CHECKOUT_LINE_SYNC_SINCE="2026-01-01"), \
                mock.patch("apps.sims.transatel.get_service",
                           return_value=SimpleNamespace(get_subscriber_by_serial=lambda s: {"status": "Active"})):
            payment = self.process(self.reserved_payment(quantity=2))
        usage = capacity.get_usage(self.user)
        self.assertEqual((usage.lines, usage.holds), (2, 0))
        self.assertEqual(capacity.checkout_holds(payment.order_ref).count(), 0)

    def webhook(self, etype, payment, event_id=""):
        # The order's own pinned payment: any other intent is ignored (U4/G1).
        intent_id = payment.stripe_payment_intent_id
        event = {"id": event_id, "type": etype,
                 "data": {"object": {"id": intent_id, "metadata": {"order_ref": payment.order_ref}}}}
        with mock.patch("apps.orders.views.stripe.Webhook.construct_event", return_value=event):
            return self.client.post("/api/v1/checkout/webhook/", data=b"{}", content_type="application/json",
                                    HTTP_STRIPE_SIGNATURE="t=1,v1=x")

    def stripe_says(self, status=None, error=None):
        """Stripe's own answer about the pinned payment (CTO V1.4 §04)."""
        def answer(intent_id):
            if error:
                raise payment_verification.StripeUnavailable(str(error))
            return {"id": intent_id, "status": status}

        patcher = mock.patch("apps.orders.payment_verification.retrieve_intent", side_effect=answer)
        retrieve = patcher.start()
        self.addCleanup(patcher.stop)
        return retrieve

    def test_cancelled_payment_gives_the_slots_back(self):
        payment = self.reserved_payment(quantity=2, status=CheckoutPayment.STATUS_PENDING)
        retrieve = self.stripe_says("canceled")
        self.assertEqual(self.webhook("payment_intent.canceled", payment).status_code, 200)
        retrieve.assert_called_once()  # Stripe was asked, not just the event trusted
        payment.refresh_from_db()
        self.assertEqual(payment.status, CheckoutPayment.STATUS_FAILED)
        self.assertEqual(capacity.checkout_holds(payment.order_ref).count(), 0)
        self.assertEqual(set(CapacityHold.objects.values_list("release_reason", flat=True)), {"payment_cancelled"})

    def test_cancel_event_not_confirmed_by_stripe_keeps_the_slots(self):
        payment = self.reserved_payment(status=CheckoutPayment.STATUS_PENDING)
        self.stripe_says("requires_payment_method")  # still payable
        self.assertEqual(self.webhook("payment_intent.canceled", payment).status_code, 200)
        payment.refresh_from_db()
        self.assertEqual(payment.status, CheckoutPayment.STATUS_PENDING)
        self.assertEqual(capacity.checkout_holds(payment.order_ref).count(), 1)

    def test_stripe_unreachable_asks_stripe_to_retry_and_keeps_the_slots(self):
        payment = self.reserved_payment(status=CheckoutPayment.STATUS_PENDING)
        self.stripe_says(error=RuntimeError("timeout"))
        res = self.webhook("payment_intent.canceled", payment, event_id="evt_1")
        self.assertEqual(res.status_code, 503)
        self.assertEqual(capacity.checkout_holds(payment.order_ref).count(), 1)
        # The event wasn't marked handled, so Stripe's retry is processed.
        self.stripe_says("canceled")
        self.assertEqual(self.webhook("payment_intent.canceled", payment, event_id="evt_1").status_code, 200)
        self.assertEqual(capacity.checkout_holds(payment.order_ref).count(), 0)

    def test_duplicate_cancel_event_does_nothing_more(self):
        payment = self.reserved_payment(status=CheckoutPayment.STATUS_PENDING)
        retrieve = self.stripe_says("canceled")
        self.webhook("payment_intent.canceled", payment, event_id="evt_2")
        res = self.webhook("payment_intent.canceled", payment, event_id="evt_2")
        self.assertTrue(res.json().get("duplicate"))
        self.assertEqual(retrieve.call_count, 1)

    def test_release_rechecks_under_the_order_lock(self):
        """If the order became paid after Stripe was asked, nothing is released."""
        payment = self.reserved_payment(status=CheckoutPayment.STATUS_PENDING)
        CheckoutPayment.objects.filter(pk=payment.pk).update(status=CheckoutPayment.STATUS_PAID)
        self.assertEqual(line_cap._release_unpaid(payment.pk, "payment_cancelled"), 0)
        self.assertEqual(capacity.checkout_holds(payment.order_ref).count(), 1)

    def test_release_refuses_a_processed_or_verified_order(self):
        for field, value in (("processed", True), ("payment_verified_at", timezone.now())):
            payment = self.reserved_payment(status=CheckoutPayment.STATUS_PENDING)
            CheckoutPayment.objects.filter(pk=payment.pk).update(**{field: value})
            self.assertEqual(line_cap._release_unpaid(payment.pk, "payment_cancelled"), 0, field)

    def test_failed_attempt_keeps_the_slots(self):
        payment = self.reserved_payment(status=CheckoutPayment.STATUS_PENDING)
        self.webhook("payment_intent.payment_failed", payment)
        self.assertEqual(capacity.checkout_holds(payment.order_ref).count(), 1)

    def test_cancel_event_never_touches_a_paid_order(self):
        payment = self.process(self.reserved_payment())
        retrieve = self.stripe_says("canceled")
        self.webhook("payment_intent.canceled", payment)
        retrieve.assert_not_called()
        self.assertEqual(self.live(payment.order_ref).count(), 1)


@CAP_ON
@override_settings(STRIPE_SECRET_KEY="sk_test_dummy")
class TidyUpTests(FulfilBase):
    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user("buyer", "buyer@example.com", "pw")

    def lapsed(self, status=CheckoutPayment.STATUS_PENDING, create_payment=True):
        ref = CheckoutPayment.new_order_ref()
        if create_payment:
            # paid_payment pins a unique intent: one order per payment (U4/G1).
            ref = paid_payment(user=self.user, status=status).order_ref
        CapacityHold.objects.create(owner=self.user, checkout_reference=ref,
                                    expires_at=timezone.now() - timedelta(minutes=1))
        return ref

    def stripe_says(self, status=None, error=None):
        """Stripe's own answer about the pinned payment (via retrieve_intent)."""
        def answer(intent_id):
            if error:
                raise payment_verification.StripeUnavailable(str(error))
            return {"id": intent_id, "status": status}

        patcher = mock.patch("apps.orders.payment_verification.retrieve_intent", side_effect=answer)
        retrieve = patcher.start()
        self.addCleanup(patcher.stop)
        return retrieve

    def test_cancelled_payment_is_released(self):
        ref = self.lapsed()
        self.stripe_says("canceled")
        self.assertEqual(line_cap.release_finished_checkouts(), 1)
        self.assertFalse(capacity.checkout_holds(ref).exists())
        self.assertEqual(CheckoutPayment.objects.get(order_ref=ref).status, CheckoutPayment.STATUS_FAILED)

    def test_a_different_intent_from_stripe_is_not_trusted(self):
        ref = self.lapsed()
        patcher = mock.patch("apps.orders.payment_verification.retrieve_intent",
                             return_value={"id": "pi_someone_else", "status": "canceled"})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.assertEqual(line_cap.release_finished_checkouts(), 0)
        self.assertTrue(capacity.checkout_holds(ref).exists())

    def test_open_or_processing_payment_is_kept(self):
        for state in ("requires_payment_method", "processing", "succeeded"):
            ref = self.lapsed()
            self.stripe_says(state)
            line_cap.release_finished_checkouts()
            self.assertTrue(capacity.checkout_holds(ref).exists(), state)

    def test_paid_order_is_never_read_or_released(self):
        ref = self.lapsed(status=CheckoutPayment.STATUS_PAID)
        retrieve = self.stripe_says("canceled")
        line_cap.release_finished_checkouts()
        retrieve.assert_not_called()
        self.assertTrue(capacity.checkout_holds(ref).exists())

    def test_stripe_error_keeps_the_slot(self):
        ref = self.lapsed()
        self.stripe_says(error=RuntimeError("timeout"))
        line_cap.release_finished_checkouts()
        self.assertTrue(capacity.checkout_holds(ref).exists())

    def test_reservation_without_an_order_is_released(self):
        ref = self.lapsed(create_payment=False)
        self.assertEqual(line_cap.release_finished_checkouts(), 1)
        self.assertFalse(capacity.checkout_holds(ref).exists())

    def test_unexpired_slots_are_not_looked_at(self):
        payment = paid_payment(user=self.user, status=CheckoutPayment.STATUS_PENDING)
        capacity.reserve_for_checkout(self.user, 1, payment.order_ref)
        retrieve = self.stripe_says("canceled")
        self.assertEqual(line_cap.release_finished_checkouts(), 0)
        retrieve.assert_not_called()

    def test_stripe_reads_are_bounded(self):
        for _ in range(3):
            self.lapsed()
        retrieve = self.stripe_says("canceled")
        line_cap.release_finished_checkouts(limit=2)
        self.assertEqual(retrieve.call_count, 2)

    def test_runs_in_the_existing_cron(self):
        self.lapsed()
        self.stripe_says("canceled")
        out = StringIO()
        call_command("release_expired_line_holds", stdout=out)
        self.assertIn("released 1 website checkout slot", out.getvalue())


GUEST_ON = override_settings(MAIN_CHECKOUT_GUEST_LIMIT_ENABLED=True, MAIN_CHECKOUT_GUEST_MAX_LINES=5)
ESIM_LOGIN = override_settings(MAIN_CHECKOUT_ESIM_REQUIRES_LOGIN=True)


class GuestTests(CapBase):
    """Addendum 03: guests keep buying physical SIMs, with a basket guard."""

    def psim(self, quantity):
        return body([plan_line(self.plan, 730, "8.00", quantity=quantity, sim="psim")], f"{8 * quantity:.2f}")

    def esim(self, quantity=1):
        return body([plan_line(self.plan, 730, "8.00", quantity=quantity, sim="esim")], f"{8 * quantity:.2f}")

    def test_guest_basket_guard_off_by_default(self):
        self.assertEqual(self.post(self.psim(6)).status_code, 200)

    def test_esim_login_is_on_by_default(self):
        res = self.post(self.esim())
        self.assertEqual(res.status_code, 401, res.content)
        self.assertEqual(res.json()["message"], "Log in or create an account to continue with eSIM")

    @GUEST_ON
    def test_guest_can_buy_up_to_five(self):
        res = self.post(self.psim(5))
        self.assertEqual(res.status_code, 200, res.content)
        payment = CheckoutPayment.objects.get()
        self.assertIsNone(payment.user)  # stays unclaimed: no account invented
        self.assertFalse(CapacityHold.objects.exists())

    @GUEST_ON
    def test_guest_order_over_five_is_refused_before_payment(self):
        res = self.post(self.psim(6))
        self.assertEqual(res.status_code, 409)
        self.assertEqual(res.json()["code"], "GUEST_LINE_LIMIT_EXCEEDED")
        self.assertEqual((res.json()["limit"], res.json()["requested"]), (5, 6))
        self.assertFalse(CheckoutPayment.objects.exists())
        self.stripe_create.assert_not_called()

    @GUEST_ON
    def test_lines_across_basket_rows_add_up(self):
        cart = [plan_line(self.plan, 730, "8.00", quantity=3, sim="psim"),
                plan_line(self.plan, 365, "10.00", quantity=3, sim="psim")]
        self.assertEqual(self.post(body(cart, "54.00")).status_code, 409)

    @GUEST_ON
    def test_phones_do_not_count(self):
        variant = ProductVariant.objects.create(
            product=Product.objects.create(name="Phone", slug="phone"), price=Decimal("199.00")
        )
        cart = [plan_line(self.plan, 730, "8.00", quantity=5, sim="psim"), product_line(variant, "199.00", quantity=2)]
        self.assertEqual(self.post(body(cart, "438.00")).status_code, 200)

    @GUEST_ON
    def test_logged_in_buyer_is_not_given_the_guest_limit(self):
        # Logged-in buyers are governed by the account limit instead (off here).
        self.assertEqual(self.post(self.psim(6), login=True).status_code, 200)

    @ESIM_LOGIN
    def test_guest_esim_needs_login(self):
        res = self.post(self.esim())
        self.assertEqual(res.status_code, 401)
        data = res.json()
        self.assertEqual((data["code"], data["reason"]), ("LOGIN_REQUIRED", "esim"))
        self.assertEqual((data["message"], data["error"]), (line_cap.ESIM_LOGIN_MESSAGE,) * 2)
        # Refused before anything exists: no order, no payment.
        self.assertFalse(CheckoutPayment.objects.exists())
        self.stripe_create.assert_not_called()

    @ESIM_LOGIN
    def test_guest_physical_sim_still_allowed(self):
        self.assertEqual(self.post(self.psim(1)).status_code, 200)

    @ESIM_LOGIN
    def test_logged_in_esim_allowed(self):
        self.assertEqual(self.post(self.esim(), login=True).status_code, 200)

    def test_guest_plan_without_a_clear_sim_type_needs_login(self):
        """Fail closed: a plan line that isn't clearly a physical SIM is treated like an eSIM."""
        for value in ("", "e-sim", "unknown"):
            with self.subTest(sim_type=value):
                line = plan_line(self.plan, 730, "8.00", sim="psim")
                line.update(simType=value, simTypeKey=value)
                line["_raw"]["metadata"]["simType"] = value
                self.assertEqual(self.post(body([line], "8.00")).status_code, 401)
        self.assertFalse(CheckoutPayment.objects.exists())

    def test_only_an_explicit_false_lets_guests_buy_an_esim(self):
        for value, blocked in ((False, False), (True, True), (None, True), ("False", True), ("", True), (0, True)):
            with self.subTest(setting=value), override_settings(MAIN_CHECKOUT_ESIM_REQUIRES_LOGIN=value):
                self.assertEqual(line_cap.esim_requires_login(), blocked)

    def test_missing_setting_blocks_guest_esim(self):
        from django.conf import settings as live

        with override_settings():
            del live.MAIN_CHECKOUT_ESIM_REQUIRES_LOGIN
            self.assertTrue(line_cap.esim_requires_login())
            self.assertEqual(self.post(self.esim()).status_code, 401)

    def test_environment_parsing_fails_closed(self):
        import os

        from core.settings import _off_only_if_explicit

        cases = {None: True, "": True, "True": True, "ture": True, "yes": True,
                 "False": False, "false": False, " FALSE ": False, "0": False, "off": False, "no": False}
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                env = {} if raw is None else {"ESIM_TEST_FLAG": raw}
                with mock.patch.dict(os.environ, env, clear=False):
                    if raw is None:
                        os.environ.pop("ESIM_TEST_FLAG", None)
                    self.assertEqual(_off_only_if_explicit("ESIM_TEST_FLAG"), expected)

    @ESIM_LOGIN
    @GUEST_ON
    def test_mixed_esim_and_psim_guest_basket_is_refused_whole(self):
        cart = [plan_line(self.plan, 730, "8.00", sim="psim"), plan_line(self.plan, 730, "8.00", sim="esim")]
        self.assertEqual(self.post(body(cart, "16.00")).status_code, 401)
        self.assertFalse(CheckoutPayment.objects.exists())


class HelperTests(CapBase):
    def test_lines_in_basket_counts_plan_quantities_only(self):
        lines = [{"type": "plan", "quantity": 2}, {"type": "product", "quantity": 3}, {"type": "plan", "quantity": 1}]
        self.assertEqual(line_cap.lines_in_basket(lines), 3)

    def test_message_plural(self):
        usage = capacity.CapacityUsage(lines=2, holds=0, limit=5)
        self.assertIn("You can add 3 more lines", line_cap.customer_message(usage))
