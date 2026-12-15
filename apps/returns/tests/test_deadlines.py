"""Advisory statutory dates (Addendum v1.1 Q10; acceptance test 08)."""

from datetime import date, datetime
from zoneinfo import ZoneInfo

from django.test import SimpleTestCase

from apps.returns.services import deadlines as d

UK = ZoneInfo("Europe/London")


class DeadlineTests(SimpleTestCase):

    def test_cancellation_uses_last_delivery(self):
        res = d.cancellation_ends([date(2026, 3, 5), date(2026, 3, 9)], verified=True)
        self.assertEqual(res.due, date(2026, 3, 23))
        self.assertEqual(res.state, d.COMPUTED)

    def test_unverified_or_missing_delivery_needs_review(self):
        self.assertEqual(d.cancellation_ends([date(2026, 3, 5)], verified=False).state, d.NEEDS_REVIEW)
        self.assertEqual(d.cancellation_ends([date(2026, 3, 5), None], verified=True).state, d.NEEDS_REVIEW)
        self.assertEqual(d.cancellation_ends([], verified=True).state, d.NEEDS_REVIEW)
        self.assertIsNone(d.cancellation_ends([], verified=True).due)

    def test_uk_local_date_not_utc(self):
        late_evening = datetime(2026, 6, 30, 23, 30, tzinfo=ZoneInfo("UTC"))  # 00:30 BST on 1 July
        self.assertEqual(d.uk_date(late_evening), date(2026, 7, 1))

    def test_return_and_refund_due(self):
        self.assertEqual(d.return_goods_due(date(2026, 3, 10)).due, date(2026, 3, 24))
        withheld = d.cancellation_refund_due(date(2026, 3, 10), may_withhold=True,
                                             goods_received_back=date(2026, 3, 20), proof_of_return=date(2026, 3, 18))
        self.assertEqual(withheld.due, date(2026, 4, 1))  # earlier of the two + 14
        waiting = d.cancellation_refund_due(date(2026, 3, 10), may_withhold=True)
        self.assertEqual(waiting.state, d.NEEDS_REVIEW)
        no_withholding = d.cancellation_refund_due(date(2026, 3, 10), may_withhold=False)
        self.assertEqual(no_withholding.due, date(2026, 3, 24))

    def test_short_term_reject_starts_after_last_trigger(self):
        res = d.short_term_reject_ends(ownership_on=date(2026, 3, 2), delivered_on=date(2026, 3, 5))
        self.assertEqual(res.due, date(2026, 4, 4))
        installed = d.short_term_reject_ends(ownership_on=date(2026, 3, 2), delivered_on=date(2026, 3, 5),
                                             installation_needed=True, installed_on=date(2026, 3, 8))
        self.assertEqual(installed.due, date(2026, 4, 7))
        missing = d.short_term_reject_ends(ownership_on=date(2026, 3, 2), delivered_on=date(2026, 3, 5),
                                           installation_needed=True)
        self.assertEqual(missing.state, d.NEEDS_REVIEW)

    def test_repair_pauses_the_30_day_clock_with_7_day_minimum(self):
        # 30 days from 5 Mar → 4 Apr; repair requested 1 Apr, back 21 Apr: 20 days paused → 24 Apr,
        # which leaves only 3 days after 21 Apr → extended to 28 Apr.
        res = d.short_term_reject_ends(ownership_on=date(2026, 3, 5), delivered_on=date(2026, 3, 5),
                                       repair_waits=[(date(2026, 4, 1), date(2026, 4, 21))])
        self.assertEqual(res.basis["paused_days"], 20)
        self.assertEqual(res.due, date(2026, 4, 28))
        open_wait = d.short_term_reject_ends(ownership_on=date(2026, 3, 5), delivered_on=date(2026, 3, 5),
                                             repair_waits=[(date(2026, 4, 1), None)])
        self.assertEqual(open_wait.state, d.NEEDS_REVIEW)

    def test_faulty_beyond_14_days_is_not_refused(self):
        """Acceptance test 08: a faulty claim after 14 days still has its 30-day right."""
        res = d.short_term_reject_ends(ownership_on=date(2026, 3, 2), delivered_on=date(2026, 3, 2))
        self.assertGreater(res.due, date(2026, 3, 16))

    def test_legal_flags_never_auto_refuse(self):
        res = d.cancellation_ends([date(2026, 3, 5)], verified=True, legal_flags=["special product"])
        self.assertEqual(res.state, d.NEEDS_REVIEW)
        self.assertIn("Legal review", res.note)

    def test_rejection_refund_due(self):
        self.assertEqual(d.rejection_refund_due(date(2026, 3, 10)).due, date(2026, 3, 24))
        self.assertEqual(d.rejection_refund_due(None).state, d.NEEDS_REVIEW)

    def test_next_alert_prefers_our_refund_obligations(self):
        items = [d.Deadline("cancellation_ends", date(2026, 3, 1), d.COMPUTED),
                 d.Deadline("return_goods_due", date(2026, 3, 5), d.COMPUTED),
                 d.Deadline("cancellation_refund_due", date(2026, 3, 20), d.COMPUTED)]
        self.assertEqual(d.next_alert(items)[:2], (date(2026, 3, 20), "cancellation_refund_due"))
        self.assertEqual(d.next_alert(items[:2])[:2], (date(2026, 3, 5), "return_goods_due"))
