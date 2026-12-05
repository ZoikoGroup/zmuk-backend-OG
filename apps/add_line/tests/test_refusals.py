"""Line-limit refusals are audited, not alerted one by one (CTO V1.4 §6.2).

Only unusual volume for one account escalates to Operations, once per window.
"""

from datetime import timedelta
from unittest import mock

from django.contrib.auth.models import User
from django.core import mail
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from apps.add_line.models import Line, LineEvent
from apps.add_line.services import capacity

LIMITS = override_settings(MAX_CONSUMER_LINES=5, LINE_LIMIT_REFUSAL_ALERT_COUNT=3,
                           LINE_LIMIT_REFUSAL_ALERT_HOURS=24)


def escalations():
    return [m for m in mail.outbox if "refused a new line" in m.subject]


@LIMITS
class RecordRefusalTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("alice", "alice@example.com", "pw")
        for _ in range(5):
            Line.objects.create(owner=self.user, status=Line.Status.ACTIVE)

    def refuse(self, n=1, route=capacity.ROUTE_WEBSITE_CHECKOUT):
        with self.captureOnCommitCallbacks(execute=True):
            for _ in range(n):
                capacity.record_refusal(self.user, route, requested=2)

    def refusals(self):
        return LineEvent.objects.filter(kind=capacity.REFUSED_KIND)

    def test_each_refusal_is_audited_with_route_and_counts(self):
        self.refuse()
        event = self.refusals().get()
        self.assertEqual(event.actor, self.user)
        self.assertEqual(event.detail, {"account_id": self.user.pk, "route": "website_checkout",
                                        "occupied": 5, "limit": 5, "requested": 2})

    def test_ordinary_refusals_send_no_email(self):
        self.refuse(2)
        self.assertEqual(self.refusals().count(), 2)
        self.assertEqual(mail.outbox, [])

    def test_unusual_volume_escalates_once_without_pii(self):
        self.refuse(3)
        self.assertEqual(len(escalations()), 1)
        alert = escalations()[0]
        self.assertIn(f"account {self.user.pk}", alert.subject)
        self.assertIn("3 times in 24h", alert.subject)
        self.assertNotIn("alice@example.com", alert.body)
        self.refuse(5)  # more refusals in the same window: no repeat email
        self.assertEqual(len(escalations()), 1)
        self.assertEqual(LineEvent.objects.filter(kind=capacity.REFUSALS_ESCALATED_KIND).count(), 1)

    def test_routes_all_count_together(self):
        self.refuse(1, capacity.ROUTE_WEBSITE_CHECKOUT)
        self.refuse(1, capacity.ROUTE_ADD_A_NUMBER)
        self.refuse(1, capacity.ROUTE_CLAIM)
        self.assertEqual(len(escalations()), 1)

    def test_old_refusals_fall_out_of_the_window(self):
        self.refuse(2)
        LineEvent.objects.update(created_at=timezone.now() - timedelta(hours=25))
        self.refuse(1)
        self.assertEqual(escalations(), [])

    def test_a_new_window_can_escalate_again(self):
        self.refuse(3)
        LineEvent.objects.update(created_at=timezone.now() - timedelta(hours=25))
        self.refuse(3)
        self.assertEqual(len(escalations()), 2)

    def test_accounts_are_counted_separately(self):
        other = User.objects.create_user("bob", "bob@example.com", "pw")
        self.refuse(2)
        with self.captureOnCommitCallbacks(execute=True):
            capacity.record_refusal(other, capacity.ROUTE_WEBSITE_CHECKOUT)
        self.assertEqual(escalations(), [])

    @override_settings(LINE_LIMIT_REFUSAL_ALERT_COUNT=0)
    def test_escalation_can_be_switched_off(self):
        self.refuse(10)
        self.assertEqual(escalations(), [])
        self.assertEqual(self.refusals().count(), 10)

    def test_a_recording_failure_never_breaks_the_refusal(self):
        with mock.patch("apps.add_line.services.audit.record", side_effect=RuntimeError("db down")):
            capacity.record_refusal(self.user, capacity.ROUTE_WEBSITE_CHECKOUT)  # must not raise
        self.assertFalse(self.refusals().exists())


@LIMITS
@override_settings(MAIN_CHECKOUT_LINE_CAP_ENABLED=True, LINE_HOLD_MINUTES=30)
class WebsiteCheckoutRefusalTests(TestCase):
    """The website checkout's 409 LINE_LIMIT_EXCEEDED is audited."""

    def test_refused_basket_is_audited(self):
        from apps.orders.tests import body, make_plan, plan_line

        user = User.objects.create_user("buyer", "buyer@example.com", "pw")
        for _ in range(4):
            Line.objects.create(owner=user, status=Line.Status.ACTIVE)
        plan = make_plan()
        client = APIClient()
        client.force_authenticate(user)
        with override_settings(STRIPE_SECRET_KEY="sk_test_dummy"), \
                mock.patch("apps.orders.views.stripe.PaymentIntent.create") as create:
            res = client.post("/api/v1/checkout/create-intent/",
                              body([plan_line(plan, 730, "8.00", quantity=3)], "24.00"), format="json")
        self.assertEqual(res.status_code, 409, res.content)
        create.assert_not_called()
        event = LineEvent.objects.get(kind=capacity.REFUSED_KIND)
        self.assertEqual((event.detail["route"], event.detail["occupied"], event.detail["requested"]),
                         ("website_checkout", 4, 3))
        self.assertEqual(mail.outbox, [])


@LIMITS
class SwitchRefusalTests(TestCase):
    """A Switch & Save checkout refused at the limit is audited after its transaction."""

    def test_refusal_from_the_switch_checkout_is_audited(self):
        from apps.switch import ordering

        user = User.objects.create_user("sam", "sam@example.com", "pw")
        usage = capacity.CapacityUsage(lines=5, holds=0, limit=5)
        refused = ordering.OrderError("LINE_LIMIT_REACHED", "full", 409, usage=usage)
        client = APIClient()
        client.force_authenticate(user)
        with mock.patch("apps.switch.views.ordering.get_owned", return_value=object()), \
                mock.patch("apps.switch.views.ordering.start_checkout", side_effect=refused):
            res = client.post("/api/switch-requests/SW-TEST/checkout/", {}, format="json")
        self.assertEqual(res.status_code, 409, res.content)
        event = LineEvent.objects.get(kind=capacity.REFUSED_KIND)
        self.assertEqual((event.detail["route"], event.detail["switch_request"]), ("switch_and_save", "SW-TEST"))

    def test_other_switch_errors_are_not_counted(self):
        from apps.switch import ordering

        user = User.objects.create_user("sam", "sam@example.com", "pw")
        client = APIClient()
        client.force_authenticate(user)
        with mock.patch("apps.switch.views.ordering.get_owned", return_value=object()), \
                mock.patch("apps.switch.views.ordering.start_checkout",
                           side_effect=ordering.OrderError("PRICE_CHANGED", "changed", 409)):
            client.post("/api/switch-requests/SW-TEST/checkout/", {}, format="json")
        self.assertFalse(LineEvent.objects.filter(kind=capacity.REFUSED_KIND).exists())
