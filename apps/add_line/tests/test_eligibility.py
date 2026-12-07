from datetime import timedelta
from io import StringIO

from django.contrib.auth.models import User
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient

from apps.add_line.models import CapacityHold, Line, LineCapOverride
from apps.add_line.services import capacity, eligibility


@override_settings(MAX_CONSUMER_LINES=5, LINE_HOLD_MINUTES=30, ADD_LINE_REAUTH_MINUTES=60)
class CapacityTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("alice", "alice@example.com", "pw")

    def test_fresh_account_has_five_slots(self):
        usage = capacity.get_usage(self.user)
        self.assertEqual((usage.used, usage.limit, usage.remaining), (0, 5, 5))

    def test_live_lines_count_but_cancelled_and_terminated_do_not(self):
        for status in (Line.Status.PENDING_ACTIVATION, Line.Status.ACTIVE, Line.Status.SUSPENDED):
            Line.objects.create(owner=self.user, status=status)
        for status in (Line.Status.CANCELLED, Line.Status.TERMINATED):
            Line.objects.create(owner=self.user, status=status)
        self.assertEqual(capacity.get_usage(self.user).lines, 3)

    def test_sixth_slot_is_blocked(self):
        for _ in range(5):
            capacity.acquire_hold(self.user)
        with self.assertRaises(capacity.CapacityExceeded) as ctx:
            capacity.acquire_hold(self.user)
        self.assertEqual(ctx.exception.usage.used, 5)

    def test_lines_and_holds_share_the_cap(self):
        for _ in range(3):
            Line.objects.create(owner=self.user, status=Line.Status.ACTIVE)
        capacity.acquire_hold(self.user)
        capacity.acquire_hold(self.user)
        with self.assertRaises(capacity.CapacityExceeded):
            capacity.acquire_hold(self.user)

    def test_expired_hold_frees_its_slot(self):
        hold = capacity.acquire_hold(self.user)
        CapacityHold.objects.filter(pk=hold.pk).update(expires_at=timezone.now() - timedelta(minutes=1))
        self.assertEqual(capacity.get_usage(self.user).holds, 0)

    def test_paid_hold_never_expires(self):
        hold = capacity.acquire_hold(self.user)
        capacity.mark_paid(hold)
        hold.refresh_from_db()
        self.assertIsNone(hold.expires_at)
        self.assertEqual(capacity.get_usage(self.user).holds, 1)
        self.assertEqual(capacity.release_expired(), 0)

    def test_released_and_consumed_holds_do_not_count(self):
        capacity.release_hold(capacity.acquire_hold(self.user), "payment_failed")
        capacity.consume_hold(capacity.acquire_hold(self.user))
        self.assertEqual(capacity.get_usage(self.user).holds, 0)

    def test_release_does_not_revive_consumed_hold(self):
        hold = capacity.acquire_hold(self.user)
        capacity.consume_hold(hold)
        capacity.release_hold(hold, "late")
        hold.refresh_from_db()
        self.assertEqual(hold.status, CapacityHold.Status.CONSUMED)

    def test_support_override_raises_the_cap(self):
        LineCapOverride.objects.create(owner=self.user, max_lines=7, reason="large household")
        for _ in range(7):
            capacity.acquire_hold(self.user)
        with self.assertRaises(capacity.CapacityExceeded):
            capacity.acquire_hold(self.user)

    def test_caps_are_per_account(self):
        other = User.objects.create_user("bob", "bob@example.com", "pw")
        for _ in range(5):
            capacity.acquire_hold(self.user)
        capacity.acquire_hold(other)  # must not raise

    def test_release_expired_command(self):
        hold = capacity.acquire_hold(self.user)
        CapacityHold.objects.filter(pk=hold.pk).update(expires_at=timezone.now() - timedelta(minutes=1))
        out = StringIO()
        call_command("release_expired_line_holds", stdout=out)
        hold.refresh_from_db()
        self.assertEqual(hold.status, CapacityHold.Status.RELEASED)
        self.assertEqual(hold.release_reason, "expired")
        self.assertIn("released 1 expired", out.getvalue())


@override_settings(MAX_CONSUMER_LINES=5, LINE_HOLD_MINUTES=30)
class CheckoutReservationTests(TestCase):
    """Five-line limit addendum (3 Dec 2026): website checkout uses the same cap."""

    def setUp(self):
        self.user = User.objects.create_user("alice", "alice@example.com", "pw")

    def own(self, n, status=Line.Status.ACTIVE):
        for _ in range(n):
            Line.objects.create(owner=self.user, status=status)

    def test_four_owned_plus_three_rejects_whole_basket(self):
        self.own(4)
        with self.assertRaises(capacity.CapacityExceeded) as ctx:
            capacity.reserve_for_checkout(self.user, 3, "CHK-A")
        self.assertEqual(ctx.exception.requested, 3)
        self.assertEqual(ctx.exception.usage.as_dict(), {"limit": 5, "occupied": 4, "remaining": 1})
        self.assertFalse(CapacityHold.objects.exists())  # nothing partly reserved

    def test_three_owned_plus_two_reserves_both(self):
        self.own(3)
        holds = capacity.reserve_for_checkout(self.user, 2, "CHK-A")
        self.assertEqual(len(holds), 2)
        self.assertEqual(capacity.get_usage(self.user).as_dict(), {"limit": 5, "occupied": 5, "remaining": 0})
        self.assertTrue(all(h.checkout_reference == "CHK-A" for h in holds))

    def test_retry_for_same_checkout_does_not_take_more(self):
        self.own(3)
        first = capacity.reserve_for_checkout(self.user, 2, "CHK-A")
        again = capacity.reserve_for_checkout(self.user, 2, "CHK-A")
        self.assertEqual({h.pk for h in first}, {h.pk for h in again})
        self.assertEqual(capacity.get_usage(self.user).holds, 2)

    def test_second_checkout_cannot_take_the_last_slot_twice(self):
        self.own(4)
        capacity.reserve_for_checkout(self.user, 1, "CHK-A")
        with self.assertRaises(capacity.CapacityExceeded):
            capacity.reserve_for_checkout(self.user, 1, "CHK-B")

    def test_checkout_and_add_line_share_the_cap(self):
        self.own(3)
        capacity.reserve_for_checkout(self.user, 1, "CHK-A")
        capacity.acquire_hold(self.user)
        with self.assertRaises(capacity.CapacityExceeded):
            capacity.reserve_for_checkout(self.user, 1, "CHK-B")
        with self.assertRaises(capacity.CapacityExceeded):
            capacity.acquire_hold(self.user)

    def test_pending_line_counts(self):
        self.own(4, Line.Status.PENDING_ACTIVATION)
        with self.assertRaises(capacity.CapacityExceeded):
            capacity.reserve_for_checkout(self.user, 2, "CHK-A")

    def test_basket_size_change_replaces_the_slots(self):
        capacity.reserve_for_checkout(self.user, 3, "CHK-A")
        holds = capacity.reserve_for_checkout(self.user, 1, "CHK-A")
        self.assertEqual(len(holds), 1)
        self.assertEqual(capacity.checkout_holds("CHK-A").count(), 1)
        self.assertEqual(capacity.get_usage(self.user).holds, 1)

    def test_expired_slots_are_not_revived_by_a_new_reservation(self):
        capacity.reserve_for_checkout(self.user, 2, "CHK-A")
        CapacityHold.objects.update(expires_at=timezone.now() - timedelta(minutes=1))
        capacity.reserve_for_checkout(self.user, 2, "CHK-A")
        capacity.mark_checkout_paid("CHK-A")
        self.assertEqual(capacity.get_usage(self.user).holds, 2)

    def test_paid_slots_never_expire_and_cron_leaves_checkout_holds_alone(self):
        capacity.reserve_for_checkout(self.user, 2, "CHK-A")
        self.assertEqual(capacity.mark_checkout_paid("CHK-A"), 2)
        self.assertEqual(capacity.release_expired(), 0)
        self.assertEqual(capacity.get_usage(self.user).holds, 2)

    def test_cron_does_not_release_unpaid_expired_checkout_holds(self):
        capacity.reserve_for_checkout(self.user, 1, "CHK-A")
        CapacityHold.objects.update(expires_at=timezone.now() - timedelta(minutes=1))
        self.assertEqual(capacity.release_expired(), 0)
        self.assertEqual(CapacityHold.objects.get().status, CapacityHold.Status.HELD)
        self.assertEqual(capacity.get_usage(self.user).holds, 0)  # but no longer counts

    def test_release_gives_slots_back(self):
        capacity.reserve_for_checkout(self.user, 2, "CHK-A")
        self.assertEqual(capacity.release_checkout_holds("CHK-A", "payment_failed"), 2)
        self.assertEqual(capacity.get_usage(self.user).remaining, 5)

    def test_line_consumes_one_slot_without_double_counting(self):
        capacity.reserve_for_checkout(self.user, 2, "CHK-A")
        capacity.mark_checkout_paid("CHK-A")
        line = Line.objects.create(owner=self.user, status=Line.Status.PENDING_ACTIVATION)
        self.assertTrue(capacity.consume_checkout_hold("CHK-A", line))
        usage = capacity.get_usage(self.user)
        self.assertEqual((usage.lines, usage.holds, usage.used), (1, 1, 2))
        self.assertEqual(CapacityHold.objects.get(status=CapacityHold.Status.CONSUMED).consumed_by, line)

    def test_consume_without_reservation_is_harmless(self):
        line = Line.objects.create(owner=self.user)
        self.assertFalse(capacity.consume_checkout_hold("CHK-OLD", line))

    def test_another_accounts_line_cannot_consume_the_slot(self):
        other = User.objects.create_user("bob", "bob@example.com", "pw")
        capacity.reserve_for_checkout(self.user, 1, "CHK-A")
        self.assertFalse(capacity.consume_checkout_hold("CHK-A", Line.objects.create(owner=other)))

    def test_sim_swap_is_the_same_line_not_another(self):
        """QA 06: a SIM-type change moves the line to a new SIM (sim_change
        reconcile sets line.sim); the account still holds the same lines."""
        from apps.sims.models import Sim

        old = Sim.objects.create(iccid="8944000000000000101", type_of_sim="UICC")
        new = Sim.objects.create(iccid="8944000000000000102", type_of_sim="eUICC")
        self.own(3)
        line = Line.objects.create(owner=self.user, sim=old, status=Line.Status.ACTIVE)
        before = capacity.get_usage(self.user).used
        line.sim = new
        line.save(update_fields=["sim"])
        self.assertEqual(capacity.get_usage(self.user).used, before)
        self.assertEqual(len(capacity.reserve_for_checkout(self.user, 1, "CHK-A")), 1)  # 4 + 1 still fits

    def test_zero_count_reserves_nothing(self):
        self.own(5)
        self.assertEqual(capacity.reserve_for_checkout(self.user, 0, "CHK-A"), [])


@override_settings(MAX_CONSUMER_LINES=5, ADD_LINE_REAUTH_MINUTES=60)
class EligibilityTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("alice", "alice@example.com", "pw")
        self.user.last_login = timezone.now()
        self.user.save()

    def test_verified_user_with_recent_login_is_eligible(self):
        result = eligibility.check(self.user)
        self.assertTrue(result.eligible)
        self.assertFalse(result.requires_reauth)

    def test_unverified_email_blocks(self):
        self.user.is_active = False
        result = eligibility.check(self.user)
        self.assertIn(eligibility.EMAIL_NOT_VERIFIED, result.reasons)

    def test_missing_email_blocks(self):
        self.user.email = ""
        self.assertIn(eligibility.EMAIL_NOT_VERIFIED, eligibility.check(self.user).reasons)

    def test_full_account_blocks(self):
        for _ in range(5):
            Line.objects.create(owner=self.user, status=Line.Status.ACTIVE)
        result = eligibility.check(self.user)
        self.assertFalse(result.eligible)
        self.assertEqual(result.reasons, [eligibility.LINE_LIMIT_REACHED])

    def test_old_or_missing_login_requires_reauth_without_blocking(self):
        self.user.last_login = timezone.now() - timedelta(minutes=61)
        result = eligibility.check(self.user)
        self.assertTrue(result.eligible)
        self.assertTrue(result.requires_reauth)

        self.user.last_login = None
        self.assertTrue(eligibility.check(self.user).requires_reauth)


@override_settings(MAX_CONSUMER_LINES=5, ADD_LINE_REAUTH_MINUTES=60)
class EligibilityApiTests(TestCase):
    URL = "/api/v1/lines/eligibility/"

    def setUp(self):
        self.user = User.objects.create_user("alice", "alice@example.com", "pw")
        self.client = APIClient()

    def test_requires_authentication(self):
        self.assertEqual(self.client.get(self.URL).status_code, 401)

    def test_response_shape(self):
        Line.objects.create(owner=self.user, status=Line.Status.ACTIVE)
        capacity.acquire_hold(self.user)
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {Token.objects.create(user=self.user).key}")

        resp = self.client.get(self.URL)

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json(), {
            "eligible": True,
            "reasons": [],
            "requires_reauth": True,  # never logged in
            "lines": {"active": 1, "in_progress": 1, "limit": 5, "remaining": 3},
        })

    def test_blocked_response_includes_message(self):
        for _ in range(5):
            Line.objects.create(owner=self.user, status=Line.Status.ACTIVE)
        self.client.force_authenticate(self.user)
        body = self.client.get(self.URL).json()
        self.assertFalse(body["eligible"])
        self.assertEqual(body["reasons"][0]["code"], "LINE_LIMIT_REACHED")
        self.assertTrue(body["reasons"][0]["message"])

    def test_login_records_last_login(self):
        """LoginAPI must set last_login, or the recent-login check can never pass."""
        self.assertIsNone(self.user.last_login)
        resp = self.client.post(
            "/api/accounts/login/", {"email": "alice@example.com", "password": "pw"}, format="json"
        )
        self.assertEqual(resp.status_code, 200)
        self.user.refresh_from_db()
        self.assertIsNotNone(self.user.last_login)
        self.assertFalse(eligibility.check(self.user).requires_reauth)
