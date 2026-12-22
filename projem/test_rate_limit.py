"""SQLite tabanlı (çok süreçli) hız sınırlayıcı testleri."""
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import testing_db  # noqa: F401  (proje importlarindan once: gercek DB'yi korur, agi kapatir)

import security  # noqa: E402
from security import (SlidingWindowLimiter, SQLiteSlidingWindowLimiter,  # noqa: E402
                      make_limiter, rate_limit_backend)

HERE = os.path.dirname(os.path.abspath(__file__))


class FakeClock:
    def __init__(self, start=1_000_000.0):
        self.now = float(start)

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class SQLiteLimiterTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="mpt_rl_test_")
        self.db = os.path.join(self.tmpdir, "rate_limit.db")

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def make(self, limit=3, window=60, scope="login", **kwargs):
        return SQLiteSlidingWindowLimiter(limit, window, scope=scope, db_path=self.db, **kwargs)

    def count_rows(self):
        conn = sqlite3.connect(self.db)
        try:
            return conn.execute("SELECT COUNT(*) FROM rate_limit_hits").fetchone()[0]
        finally:
            conn.close()

    def test_basic_limit(self):
        lim = self.make(limit=3)
        self.assertEqual(lim.retry_after("k"), 0)
        self.assertEqual([lim.hit("k") for _ in range(3)], [1, 2, 3])
        self.assertTrue(lim.is_limited("k"))
        self.assertGreater(lim.retry_after("k"), 0)
        self.assertFalse(lim.is_limited("baska-anahtar"))

    def test_limit_shared_between_two_instances(self):
        """Aynı dosyayı paylaşan iki örnek (iki süreci temsil eder) ortak sayar."""
        a = self.make(limit=4)
        b = self.make(limit=4)
        a.hit("ip|mail")
        b.hit("ip|mail")
        a.hit("ip|mail")
        self.assertFalse(b.is_limited("ip|mail"))
        self.assertEqual(b.hit("ip|mail"), 4)
        self.assertTrue(a.is_limited("ip|mail"))
        self.assertTrue(b.is_limited("ip|mail"))
        b.reset("ip|mail")
        self.assertFalse(a.is_limited("ip|mail"))

    def test_scopes_are_independent(self):
        login = self.make(limit=2, scope="login")
        register = self.make(limit=2, scope="register")
        login.hit("1.2.3.4")
        login.hit("1.2.3.4")
        self.assertTrue(login.is_limited("1.2.3.4"))
        self.assertFalse(register.is_limited("1.2.3.4"))
        login.clear()
        register.hit("1.2.3.4")
        self.assertFalse(login.is_limited("1.2.3.4"))
        self.assertEqual(register.hit("1.2.3.4"), 2)

    def test_window_expiry_with_patched_time(self):
        lim = self.make(limit=2, window=100)
        with patch.object(security.time, "time", return_value=5_000.0):
            lim.hit("k")
        with patch.object(security.time, "time", return_value=5_040.0):
            lim.hit("k")
            self.assertTrue(lim.is_limited("k"))
            # En eski kayıt 5000'de: 5100'de pencereden çıkar -> ~60 sn
            self.assertEqual(lim.retry_after("k"), 61)
        with patch.object(security.time, "time", return_value=5_099.0):
            self.assertTrue(lim.is_limited("k"))
        with patch.object(security.time, "time", return_value=5_100.5):
            self.assertFalse(lim.is_limited("k"))
            self.assertEqual(lim.hit("k"), 2)  # eski kayıt silindi, 5040 + yeni
            self.assertTrue(lim.is_limited("k"))
        with patch.object(security.time, "time", return_value=5_300.0):
            self.assertFalse(lim.is_limited("k"))

    def test_retry_after_when_over_limit(self):
        clock = FakeClock()
        lim = self.make(limit=2, window=100, clock=clock)
        for _ in range(4):  # limit aşılmış olsa bile hit kaydedilir
            lim.hit("k")
            clock.advance(10)
        # 4 kayıt: t0, t0+10, t0+20, t0+30; şimdi t0+40. Limitin altına inmek için
        # t0+20 kaydının düşmesi gerekir -> t0+120 -> 80 sn
        self.assertEqual(lim.retry_after("k"), 81)

    def test_cleanup_removes_expired_rows(self):
        clock = FakeClock()
        lim = self.make(limit=5, window=10, clock=clock, cleanup_interval=3600)
        for key in ("a", "b", "c"):
            lim.hit(key)
        self.assertEqual(self.count_rows(), 3)
        clock.advance(30)
        other = self.make(limit=5, window=10, scope="baska", clock=clock)
        other.hit("z")
        lim.cleanup()
        # Yalnızca bu scope'un süresi dolanlar silinir
        self.assertEqual(self.count_rows(), 1)

    def test_periodic_cleanup_on_hit(self):
        clock = FakeClock()
        lim = self.make(limit=5, window=10, clock=clock, cleanup_interval=60)
        lim.hit("a")  # ilk hit'te temizlik çalışır (_last_cleanup=0)
        lim.hit("b")
        clock.advance(30)
        lim.hit("c")  # aralık dolmadı: a/b kalır
        self.assertEqual(self.count_rows(), 3)
        clock.advance(31)
        lim.hit("d")  # aralık doldu: süresi dolan a, b, c silinir
        self.assertEqual(self.count_rows(), 1)

    def test_thread_safety(self):
        lim = self.make(limit=1000, window=600)
        errors = []

        def worker():
            try:
                for _ in range(25):
                    lim.hit("ortak")
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(lim.hit("ortak"), 101)

    def test_multi_process(self):
        """İki ayrı Python süreci aynı dosyaya yazar; sayım ortaktır."""
        code = (
            "import sys; sys.path.insert(0, sys.argv[1]);"
            "from security import SQLiteSlidingWindowLimiter as L;"
            "lim = L(1000, 600, scope='mp', db_path=sys.argv[2]);"
            "[lim.hit('k') for _ in range(20)]"
        )
        env = {k: v for k, v in os.environ.items()}
        procs = [subprocess.Popen([sys.executable, "-c", code, HERE, self.db], env=env,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                 for _ in range(2)]
        for p in procs:
            out, err = p.communicate(timeout=120)
            self.assertEqual(p.returncode, 0, err.decode("utf-8", "replace"))
        lim = self.make(limit=1000, window=600, scope="mp")
        self.assertEqual(lim.hit("k"), 41)

    def test_fail_open_on_db_error(self):
        bad = os.path.join(self.tmpdir, "yok_klasor", "alt", "rl.db")
        lim = SQLiteSlidingWindowLimiter(2, 60, scope="x", db_path=bad)
        with self.assertLogs("security", level="ERROR"):
            self.assertEqual(lim.hit("k"), 0)
        with self.assertLogs("security", level="ERROR"):
            self.assertEqual(lim.retry_after("k"), 0)
        with self.assertLogs("security", level="ERROR"):
            lim.reset("k")

    def test_env_rate_limit_db(self):
        lim = SQLiteSlidingWindowLimiter(2, 60, scope="envtest")
        with patch.dict(os.environ, {"RATE_LIMIT_DB": self.db}):
            self.assertEqual(lim.db_path, self.db)
            lim.hit("k")
        self.assertEqual(self.count_rows(), 1)

    def test_default_db_is_app_db(self):
        import config

        lim = SQLiteSlidingWindowLimiter(2, 60, scope="appdb")
        with patch.dict(os.environ, {}):
            os.environ.pop("RATE_LIMIT_DB", None)
            self.assertEqual(lim.db_path, config.DB_PATH)
        self.assertFalse(testing_db.is_protected_path(lim.db_path))


class LimiterFactoryTests(unittest.TestCase):
    def test_default_backend_is_memory(self):
        with patch.dict(os.environ, {}):
            os.environ.pop("RATE_LIMIT_BACKEND", None)
            self.assertEqual(rate_limit_backend(), "memory")
            self.assertIsInstance(make_limiter("x", 3, 60), SlidingWindowLimiter)

    def test_sqlite_backend_from_env(self):
        with patch.dict(os.environ, {"RATE_LIMIT_BACKEND": "SQLite"}):
            lim = make_limiter("login", 5, 900, db_path=":memory:")
        self.assertIsInstance(lim, SQLiteSlidingWindowLimiter)
        self.assertEqual((lim.limit, lim.window, lim.scope), (5, 900.0, "login"))

    def test_unknown_backend_falls_back(self):
        with patch.dict(os.environ, {"RATE_LIMIT_BACKEND": "redis"}):
            with self.assertLogs("security", level="WARNING"):
                self.assertEqual(rate_limit_backend(), "memory")

    def test_same_interface(self):
        for name in ("retry_after", "is_limited", "hit", "reset", "clear"):
            self.assertTrue(callable(getattr(SlidingWindowLimiter, name)))
            self.assertTrue(callable(getattr(SQLiteSlidingWindowLimiter, name)))

    def test_module_limiters_exist(self):
        for lim in (security.login_limiter, security.login_ip_limiter, security.register_limiter):
            self.assertTrue(hasattr(lim, "hit") and hasattr(lim, "retry_after"))


if __name__ == "__main__":
    unittest.main()
