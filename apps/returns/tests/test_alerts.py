"""Returns deadline alerts (Addendum v1.1 Q10): advisory emails, never a refusal."""

from datetime import timedelta
from io import StringIO
from unittest import mock

from django.core import mail
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone

from apps.returns.models import ReturnCase, ReturnEvent
from apps.returns.services import alerts, cases
from apps.returns.tests.helpers import delivered, device_order, staff

EN, S, F = ReturnCase.Entitlement, ReturnCase.Status, ReturnCase.Financial


def paid_order(**kw):
    """A device order verified as paid (real paid orders always carry payment_verified_at)."""
    payment, items, variant = device_order(**kw)
    payment.payment_verified_at = timezone.now() - timedelta(days=5)
    payment.save(update_fields=["payment_verified_at"])
    return payment, items, variant


@override_settings(RETURNS_ALERT_EMAIL="returns-team@zoiko.test", RETURNS_DEADLINE_ALERT_DAYS=2)
class DeadlineAlertTests(TestCase):

    def setUp(self):
        self.assessor = staff("assessor", "Returns: Operations assessor")
        self.fulfil = staff("fulfil", "Fulfilment: Delivery evidence")
        self.payment, self.items, _ = paid_order()
        delivered(self.payment, self.items[0], self.fulfil)  # courier-confirmed: no "needs review"
        self.case = cases.create_case(self.payment, items=[(self.items[0], 1)], reason=ReturnCase.Reason.FAULTY,
                                      channel=ReturnCase.Channel.PORTAL_GUEST, requested_remedy="refund")
        cases.decide_entitlement(self.case, actor=self.assessor, decision=EN.UPHELD, remedy="refund")

    def decided_days_ago(self, days):
        """The faulty-goods refund is due 14 days after the decision."""
        ReturnCase.objects.filter(pk=self.case.pk).update(decided_at=timezone.now() - timedelta(days=days))

    def run_job(self, *args):
        out = StringIO()
        call_command("send_return_deadline_alerts", *args, stdout=out, stderr=StringIO())
        return out.getvalue()

    def sent(self):
        return ReturnEvent.objects.filter(case=self.case, kind="deadline_alert")

    def test_nothing_to_say_when_deadline_is_far(self):
        self.assertIn("No new", self.run_job())
        self.assertEqual(len(mail.outbox), 0)

    def test_due_soon_is_sent_once(self):
        self.decided_days_ago(13)  # 1 day left
        self.run_job()
        self.assertEqual(len(mail.outbox), 1)
        msg = mail.outbox[0]
        self.assertEqual(msg.to, ["returns-team@zoiko.test"])
        self.assertIn(self.case.reference, msg.body)
        self.assertIn("Faulty-goods refund due", msg.body)
        self.assertNotIn("buyer@example.com", msg.body)  # references only
        self.assertNotIn("ACTION NEEDED", msg.subject)
        self.run_job()
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(self.sent().count(), 1)

    def test_overdue_repeats_daily(self):
        self.decided_days_ago(16)
        self.run_job()
        self.assertIn("ACTION NEEDED", mail.outbox[0].subject)
        self.assertIn("overdue", mail.outbox[0].body)
        self.run_job()
        self.assertEqual(len(mail.outbox), 1)  # same day: not again
        tomorrow = alerts.uk_today() + timedelta(days=1)
        with mock.patch("apps.returns.services.alerts.uk_today", return_value=tomorrow):
            self.run_job()
        self.assertEqual(len(mail.outbox), 2)

    def test_no_alert_once_refunded_or_closed(self):
        self.decided_days_ago(16)
        ReturnCase.objects.filter(pk=self.case.pk).update(financial_status=F.SUCCEEDED)
        self.run_job()
        self.assertEqual(len(mail.outbox), 0)
        ReturnCase.objects.filter(pk=self.case.pk).update(financial_status=F.NONE, status=S.CLOSED)
        self.run_job()
        self.assertEqual(len(mail.outbox), 0)

    def test_unverified_delivery_needs_review(self):
        payment, items, _ = paid_order(sku="PH-7")  # no delivery evidence at all
        case = cases.create_case(payment, items=[(items[0], 1)], reason=ReturnCase.Reason.FAULTY,
                                 channel=ReturnCase.Channel.PORTAL_GUEST)
        self.run_job()
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn(case.reference, mail.outbox[0].body)
        self.assertIn("Start trigger missing: delivery", mail.outbox[0].body)
        self.assertNotIn(self.case.reference, mail.outbox[0].body)  # the delivered case has nothing to say

    def test_awaiting_goods_back_is_not_alerted(self):
        payment, items, _ = paid_order(sku="PH-8")
        delivered(payment, items[0], self.fulfil)
        cases.create_case(payment, items=[(items[0], 1)], reason=ReturnCase.Reason.CHANGE_OF_MIND,
                          channel=ReturnCase.Channel.PORTAL_GUEST)
        self.run_job()
        self.assertEqual(len(mail.outbox), 0)

    def test_failed_email_is_retried_next_run(self):
        self.decided_days_ago(13)
        with mock.patch("django.core.mail.EmailMessage.send", side_effect=OSError("smtp down")):
            self.run_job()
        self.assertEqual(self.sent().count(), 0)
        self.run_job()
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(self.sent().count(), 1)

    def test_dry_run_changes_nothing(self):
        self.decided_days_ago(16)
        out = self.run_job("--dry-run")
        self.assertIn("Dry run", out)
        self.assertIn(self.case.reference, out)
        self.assertEqual((len(mail.outbox), self.sent().count()), (0, 0))

    def test_alerts_never_change_the_case(self):
        self.decided_days_ago(30)
        before = ReturnCase.objects.values("status", "entitlement", "financial_status").get(pk=self.case.pk)
        self.run_job()
        after = ReturnCase.objects.values("status", "entitlement", "financial_status").get(pk=self.case.pk)
        self.assertEqual(before, after)

    def test_queue_date_is_refreshed(self):
        ReturnCase.objects.filter(pk=self.case.pk).update(next_deadline=None, next_deadline_label="")
        self.run_job()
        self.case.refresh_from_db()
        self.assertEqual(self.case.next_deadline_label, "rejection_refund_due")
        self.assertIsNotNone(self.case.next_deadline)
