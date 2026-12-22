"""Abonelik altyapısı (subscriptions.py) testleri: grant/extend/revoke/expire, denetim kaydı, throttled kanca."""
import os
import sys
import unittest
import uuid
from datetime import timedelta
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import testing_db  # noqa: F401  (proje importlarindan once: gercek DB'yi korur, agi kapatir)

import subscriptions  # noqa: E402
from db.schema import get_connection  # noqa: E402


def _create_user(is_premium=0, premium_until=None, is_admin=0):
    email = f"sub-{uuid.uuid4().hex[:12]}@example.com"
    subscriptions.ensure_schema()
    conn = get_connection()
    try:
        cur = conn.execute(
            "INSERT INTO users (email, password_hash, is_premium, is_admin, demo_used, premium_until) "
            "VALUES (?, 'x', ?, ?, 0, ?)",
            (email, is_premium, is_admin, premium_until),
        )
        conn.commit()
        return cur.lastrowid
    finally:
        conn.close()


def _user_row(user_id):
    conn = get_connection()
    try:
        return conn.execute(
            "SELECT is_premium, premium_until, is_admin FROM users WHERE id = ?", (user_id,)
        ).fetchone()
    finally:
        conn.close()


def _events(user_id):
    return subscriptions.list_events(user_id=user_id, limit=100)


class TestSchema(unittest.TestCase):
    def test_ensure_schema_idempotent(self):
        subscriptions.ensure_schema()
        subscriptions._SCHEMA_READY.clear()
        subscriptions.ensure_schema()  # ikinci kez gerçekten çalışsın
        conn = get_connection()
        try:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(users)")}
            ev_cols = {r[1] for r in conn.execute("PRAGMA table_info(subscription_events)")}
        finally:
            conn.close()
        self.assertIn("premium_until", cols)
        self.assertTrue({"user_id", "action", "plan", "until", "actor_user_id", "note", "created_at"} <= ev_cols)

    def test_iso_helpers(self):
        dt = subscriptions.coerce_until("2099-01-31")
        self.assertEqual(subscriptions.to_iso(dt), "2099-01-31T23:59:59Z")
        self.assertEqual(subscriptions.parse_iso("2099-01-31T23:59:59Z"), dt)
        self.assertIsNone(subscriptions.parse_iso("gecersiz"))
        with self.assertRaises(subscriptions.SubscriptionError):
            subscriptions.coerce_until("2099-13-45")


class TestGrantExtendRevoke(unittest.TestCase):
    def test_grant_days(self):
        uid = _create_user()
        before = subscriptions.utcnow()
        sub = subscriptions.grant_premium(uid, days=30, actor_user_id=None, note="test")
        self.assertTrue(sub["active"])
        self.assertFalse(sub["unlimited"])
        until = subscriptions.parse_iso(sub["premium_until"])
        self.assertAlmostEqual((until - before).total_seconds(), 30 * 86400, delta=60)
        self.assertIn(sub["days_left"], (29, 30))
        is_premium, premium_until, _ = _user_row(uid)
        self.assertEqual(is_premium, 1)
        self.assertEqual(premium_until, sub["premium_until"])
        ev = _events(uid)
        self.assertEqual(ev[0]["action"], "grant")
        self.assertEqual(ev[0]["plan"], "30d")
        self.assertEqual(ev[0]["until"], sub["premium_until"])
        self.assertEqual(ev[0]["note"], "test")

    def test_grant_unlimited(self):
        uid = _create_user()
        sub = subscriptions.grant_premium(uid)
        self.assertTrue(sub["active"])
        self.assertTrue(sub["unlimited"])
        self.assertIsNone(sub["premium_until"])
        self.assertEqual(_events(uid)[0]["plan"], "unlimited")

    def test_grant_until_date_and_actor(self):
        admin_id = _create_user(is_admin=1)
        uid = _create_user()
        sub = subscriptions.grant_premium(uid, until="2099-01-31", actor_user_id=admin_id)
        self.assertEqual(sub["premium_until"], "2099-01-31T23:59:59Z")
        self.assertEqual(sub["premium_until_display"], "31.01.2099")
        ev = _events(uid)[0]
        self.assertEqual(ev["plan"], "custom")
        self.assertEqual(ev["actor_user_id"], admin_id)
        self.assertTrue(ev["actor_email"].startswith("sub-"))

    def test_grant_invalid(self):
        uid = _create_user()
        with self.assertRaises(subscriptions.SubscriptionError):
            subscriptions.grant_premium(uid, until="2000-01-01")  # geçmiş tarih
        with self.assertRaises(subscriptions.SubscriptionError):
            subscriptions.grant_premium(uid, days=0)
        with self.assertRaises(subscriptions.SubscriptionError):
            subscriptions.grant_premium(uid, days=30, until="2099-01-01")
        with self.assertRaises(subscriptions.SubscriptionError):
            subscriptions.grant_premium(999999999, days=30)  # kullanıcı yok
        self.assertEqual(_user_row(uid)[0], 0)
        self.assertEqual(_events(uid), [])

    def test_extend_active_adds_to_end(self):
        uid = _create_user()
        first = subscriptions.grant_premium(uid, days=10)
        sub = subscriptions.extend_premium(uid, 30)
        delta = subscriptions.parse_iso(sub["premium_until"]) - subscriptions.parse_iso(first["premium_until"])
        self.assertEqual(delta, timedelta(days=30))
        self.assertEqual(_events(uid)[0]["action"], "extend")

    def test_extend_non_premium_starts_now(self):
        uid = _create_user()
        before = subscriptions.utcnow()
        sub = subscriptions.extend_premium(uid, 30)
        self.assertTrue(sub["active"])
        until = subscriptions.parse_iso(sub["premium_until"])
        self.assertAlmostEqual((until - before).total_seconds(), 30 * 86400, delta=60)

    def test_extend_expired_starts_now(self):
        past = subscriptions.to_iso(subscriptions.utcnow() - timedelta(days=5))
        uid = _create_user(is_premium=1, premium_until=past)
        before = subscriptions.utcnow()
        sub = subscriptions.extend_premium(uid, 30)
        until = subscriptions.parse_iso(sub["premium_until"])
        self.assertAlmostEqual((until - before).total_seconds(), 30 * 86400, delta=60)

    def test_extend_unlimited_stays_unlimited(self):
        uid = _create_user(is_premium=1, premium_until=None)
        sub = subscriptions.extend_premium(uid, 30)
        self.assertTrue(sub["unlimited"])
        ev = _events(uid)[0]
        self.assertEqual(ev["action"], "extend")
        self.assertIsNone(ev["until"])
        self.assertIn("süresiz", ev["note"])

    def test_revoke(self):
        uid = _create_user()
        subscriptions.grant_premium(uid, days=30)
        sub = subscriptions.revoke_premium(uid, note="iade")
        self.assertFalse(sub["active"])
        self.assertFalse(sub["is_premium"])
        self.assertEqual(_user_row(uid)[:2], (0, None))
        self.assertEqual([e["action"] for e in _events(uid)], ["revoke", "grant"])

    def test_set_admin_and_self_protection(self):
        uid = _create_user()
        sub = subscriptions.set_admin(uid, True, actor_user_id=None)
        self.assertTrue(sub["is_admin"])
        self.assertTrue(sub["has_access"])
        with self.assertRaises(subscriptions.SubscriptionError):
            subscriptions.set_admin(uid, False, actor_user_id=uid)
        self.assertEqual(_user_row(uid)[2], 1)
        subscriptions.set_admin(uid, False, actor_user_id=None)
        self.assertEqual(_user_row(uid)[2], 0)
        self.assertEqual([e["action"] for e in _events(uid)], ["admin_off", "admin_on"])

    def test_get_subscription_missing_user(self):
        self.assertIsNone(subscriptions.get_subscription(999999999))


class TestExpire(unittest.TestCase):
    def test_expire_overdue(self):
        uid = _create_user()
        subscriptions.grant_premium(uid, days=10)
        future = subscriptions.utcnow() + timedelta(days=11)
        # expire_overdue çalışmadan önce de get_subscription süresi geçmiş olarak raporlar
        pending = subscriptions.get_subscription(uid, now=future)
        self.assertFalse(pending["active"])
        self.assertTrue(pending["expired"])

        count = subscriptions.expire_overdue(now=future)
        self.assertGreaterEqual(count, 1)
        sub = subscriptions.get_subscription(uid, now=future)
        self.assertFalse(sub["is_premium"])
        self.assertTrue(sub["expired"])
        self.assertIsNotNone(sub["premium_until"])  # geçmiş bitiş tarihi bilgi olarak korunur
        ev = _events(uid)[0]
        self.assertEqual(ev["action"], "expire")
        self.assertIsNone(ev["actor_user_id"])
        # ikinci çalıştırma aynı kullanıcı için tekrar olay yazmaz
        subscriptions.expire_overdue(now=future)
        self.assertEqual([e["action"] for e in _events(uid)], ["expire", "grant"])

    def test_not_yet_expired_untouched(self):
        uid = _create_user()
        subscriptions.grant_premium(uid, days=10)
        subscriptions.expire_overdue(now=subscriptions.utcnow() + timedelta(days=9))
        self.assertEqual(_user_row(uid)[0], 1)

    def test_unlimited_and_legacy_premium_never_expire(self):
        legacy = _create_user(is_premium=1, premium_until=None)  # eski premium kullanıcılar
        unlimited = _create_user()
        subscriptions.grant_premium(unlimited)
        subscriptions.expire_overdue(now=subscriptions.utcnow() + timedelta(days=3650))
        self.assertEqual(_user_row(legacy)[0], 1)
        self.assertEqual(_user_row(unlimited)[0], 1)
        self.assertTrue(subscriptions.get_subscription(legacy)["unlimited"])

    def test_expire_with_patched_clock(self):
        uid = _create_user()
        subscriptions.grant_premium(uid, days=1)
        later = subscriptions.utcnow() + timedelta(days=2)
        with patch.object(subscriptions, "utcnow", return_value=later):
            subscriptions.expire_overdue()
        self.assertEqual(_user_row(uid)[0], 0)


class TestThrottle(unittest.TestCase):
    def setUp(self):
        subscriptions.reset_throttle()

    def tearDown(self):
        subscriptions.reset_throttle()

    def test_maybe_expire_is_throttled(self):
        with patch.object(subscriptions, "expire_overdue", return_value=0) as mock_expire:
            self.assertEqual(subscriptions.maybe_expire_overdue(interval_seconds=3600), 0)
            self.assertIsNone(subscriptions.maybe_expire_overdue(interval_seconds=3600))
            self.assertIsNone(subscriptions.maybe_expire_overdue(interval_seconds=3600))
            self.assertEqual(mock_expire.call_count, 1)
            subscriptions.maybe_expire_overdue(interval_seconds=0)
            self.assertEqual(mock_expire.call_count, 2)

    def test_maybe_expire_swallows_errors(self):
        with patch.object(subscriptions, "expire_overdue", side_effect=RuntimeError("db kilitli")):
            self.assertIsNone(subscriptions.maybe_expire_overdue(interval_seconds=0))

    def test_concurrent_calls_run_once(self):
        import threading
        import time
        calls = []
        gate = threading.Event()

        def slow_expire():
            calls.append(1)
            gate.wait(2)
            return 0

        with patch.object(subscriptions, "expire_overdue", side_effect=slow_expire):
            threads = [threading.Thread(target=subscriptions.maybe_expire_overdue, kwargs={"interval_seconds": 0})
                       for _ in range(5)]
            for t in threads:
                t.start()
            time.sleep(0.3)  # diğer thread'ler kilidi denesin
            gate.set()
            for t in threads:
                t.join(5)
        self.assertGreaterEqual(len(calls), 1)
        self.assertLess(len(calls), 5)


class TestRequestHook(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = testing_db.import_app()

    def setUp(self):
        subscriptions.reset_throttle()
        self.client = self.app.test_client()

    def tearDown(self):
        subscriptions.reset_throttle()

    def test_init_app_idempotent(self):
        hooks_before = list(self.app.before_request_funcs.get(None, []))
        subscriptions.init_app(self.app)
        self.assertEqual(hooks_before, self.app.before_request_funcs.get(None, []))
        self.assertIn(subscriptions._before_request_hook, hooks_before)

    def test_expired_user_loses_premium_on_next_request(self):
        past = subscriptions.to_iso(subscriptions.utcnow() - timedelta(hours=1))
        uid = _create_user(is_premium=1, premium_until=past)
        r = self.client.get("/kvkk")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(_user_row(uid)[0], 0)
        self.assertEqual(_events(uid)[0]["action"], "expire")

    def test_hook_throttled_between_requests(self):
        with patch.object(subscriptions, "expire_overdue", return_value=0) as mock_expire:
            self.client.get("/kvkk")
            self.client.get("/risk-bildirimi")
            self.client.get("/kullanim-kosullari")
        self.assertEqual(mock_expire.call_count, 1)

    def test_logged_in_expired_user_premium_flag_false(self):
        email = f"sub-hook-{uuid.uuid4().hex[:10]}@example.com"
        user = testing_db.login_test_user(self.client, email=email)
        subscriptions.grant_premium(user.id, days=5)
        later = subscriptions.utcnow() + timedelta(days=6)
        with patch.object(subscriptions, "utcnow", return_value=later):
            r = self.client.get("/abonelik")
        self.assertEqual(r.status_code, 200)
        from auth import User
        self.assertFalse(User.get_by_id(user.id).is_premium)
        self.assertIn("süresi doldu", r.get_data(as_text=True))


class TestScripts(unittest.TestCase):
    """scripts/promote_premium.py ve promote_admin.py (geçici DB üzerinde)."""

    def _email(self, uid):
        return subscriptions.get_subscription(uid)["email"]

    def test_promote_premium_cli(self):
        import contextlib
        import io
        from scripts import promote_premium
        uid = _create_user()
        email = self._email(uid).upper()  # büyük/küçük harf duyarsız arama
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(promote_premium.main([email, "--days", "30", "--note", "cli"]), 0)
            sub = subscriptions.get_subscription(uid)
            self.assertTrue(sub["active"])
            self.assertIn(sub["days_left"], (29, 30))
            self.assertEqual(promote_premium.main([email, "--extend", "10"]), 0)
            self.assertIn(subscriptions.get_subscription(uid)["days_left"], (39, 40))
            self.assertEqual(promote_premium.main([email, "--revoke"]), 0)
            self.assertFalse(subscriptions.get_subscription(uid)["is_premium"])
            self.assertEqual(promote_premium.main([email]), 0)
            self.assertTrue(subscriptions.get_subscription(uid)["unlimited"])
            self.assertEqual(promote_premium.main([email, "--until", "2000-01-01"]), 2)
            self.assertEqual(promote_premium.main(["yok-" + uuid.uuid4().hex + "@example.com"]), 1)
        self.assertIn("BAŞARILI", out.getvalue())
        actions = [e["action"] for e in _events(uid)]
        self.assertEqual(actions, ["grant", "revoke", "extend", "grant"])
        self.assertEqual(_events(uid)[-1]["note"], "cli")

    def test_promote_admin_cli(self):
        import contextlib
        import io
        from scripts import promote_admin
        uid = _create_user()
        email = self._email(uid)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(promote_admin.main([email, "--premium-days", "365"]), 0)
            sub = subscriptions.get_subscription(uid)
            self.assertTrue(sub["is_admin"])
            self.assertTrue(sub["active"])
            self.assertEqual(promote_admin.main([email, "--revoke"]), 0)
            self.assertFalse(subscriptions.get_subscription(uid)["is_admin"])
            self.assertEqual(promote_admin.main(["yok-" + uuid.uuid4().hex + "@example.com"]), 1)


if __name__ == "__main__":
    unittest.main()
