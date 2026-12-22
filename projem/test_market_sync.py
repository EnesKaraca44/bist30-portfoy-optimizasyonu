"""market_sync.py testleri: GitHub Actions tahmin verisinin uygulama DB'sine çekilmesi.

Tamamen çevrimdışı: requests.get, yerel fixture dosyalarını (tahmin_verisi.db + durum.json)
sunan sahte bir fonksiyonla değiştirilir. Her test kendi geçici hedef DB'sini kullanır.
"""
import io
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from datetime import date, datetime, timedelta, timezone
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import testing_db  # noqa: F401  (proje importlarindan once: gercek DB'yi korur, agi kapatir)

import market_data  # noqa: E402
import market_sync  # noqa: E402
from db import schema  # noqa: E402

BASE = "https://example.invalid/tahmin-verisi"

_PORTFOY_PERFORMANS_DDL = """
    CREATE TABLE portfoy_performans (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        tahmin_tarihi TEXT NOT NULL,
        tahmin_horizon INTEGER NOT NULL,
        portfoy_tahmini_getiri REAL,
        portfoy_gerceklesen_getiri REAL,
        portfoy_hatasi REAL,
        portfoy_agirliklari TEXT,
        benchmark_getiri REAL,
        alpha REAL,
        var_95 REAL,
        portfoy_vol REAL,
        yukselis_olasiligi REAL,
        UNIQUE(tahmin_tarihi, tahmin_horizon)
    )
"""


def _iso(dt):
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


class FakeResponse:
    def __init__(self, status_code=200, body=b"", headers=None, json_data=None):
        self.status_code = status_code
        self._body = body
        self.headers = dict(headers or {})
        self._json = json_data
        self.closed = False

    def json(self):
        if self._json is None:
            return json.loads(self._body.decode("utf-8"))
        return self._json

    def iter_content(self, chunk_size=1024):
        for i in range(0, len(self._body), chunk_size):
            yield self._body[i:i + chunk_size]

    def close(self):
        self.closed = True


class FakeServer:
    """tahmin-verisi dalını taklit eder: durum.json (ETag'li) + tahmin_verisi.db."""

    def __init__(self, root):
        self.root = root
        self.calls = []
        self.etag = None
        self.extra_db_headers = {}

    def get(self, url, headers=None, stream=False, timeout=None, **kwargs):
        headers = headers or {}
        self.calls.append((url, dict(headers)))
        name = url.rsplit("/", 1)[-1]
        path = os.path.join(self.root, name)
        if not url.startswith(BASE) or not os.path.isfile(path):
            return FakeResponse(404)
        with open(path, "rb") as f:
            body = f.read()
        if name == market_sync.STATUS_FILE:
            if self.etag and headers.get("If-None-Match") == self.etag:
                return FakeResponse(304, headers={"ETag": self.etag})
            return FakeResponse(200, body, headers={"ETag": self.etag} if self.etag else {})
        hdrs = {"Content-Length": str(len(body))}
        hdrs.update(self.extra_db_headers)
        return FakeResponse(200, body, headers=hdrs)

    def requested(self, filename):
        return [c for c in self.calls if c[0].endswith("/" + filename)]


class MarketSyncTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="market_sync_test_")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.remote = os.path.join(self.tmp, "remote")
        os.makedirs(self.remote)
        self.target = os.path.join(self.tmp, "app.db")
        self._make_target()
        self.server = FakeServer(self.remote)

        patches = [
            mock.patch.object(market_sync, "_db_path", lambda: self.target),
            mock.patch.object(market_sync.requests, "get", side_effect=self.server.get),
            mock.patch.dict(os.environ, {
                "MARKET_DATA_BASE_URL": BASE,
                "MARKET_SYNC_TIMEOUT": "5",
            }),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.leaderboard = mock.Mock(return_value={"success": True, "users_scored": 2, "message": "2 kullanici skorlandi."})
        p = mock.patch("portfolio_vs_ai_scorer.run_leaderboard_scoring", self.leaderboard)
        p.start()
        self.addCleanup(p.stop)

    # --- fixture'lar -----------------------------------------------------

    def _make_target(self):
        conn = sqlite3.connect(self.target)
        try:
            conn.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, email TEXT)")
            conn.execute("INSERT INTO users (email) VALUES ('gizli@example.com')")
            conn.commit()
        finally:
            conn.close()

    def publish(self, weekly_date="2026-12-18", updated_at=None, last_job="weekly",
                n_tickers=3, extra_sql=None, sha_override=None, monthly=True):
        """Uzak dala yeni bir tahmin_verisi.db + durum.json yayınlar; durum dict'ini döndürür."""
        updated_at = updated_at or _iso(datetime.now(timezone.utc))
        src = os.path.join(self.tmp, f"src_{len(os.listdir(self.tmp))}.db")
        conn = sqlite3.connect(src)
        try:
            conn.execute(schema._TAHMINLER_DDL)
            conn.execute(schema._BEKLENEN_GETIRILER_DDL)
            conn.execute(_PORTFOY_PERFORMANS_DDL)
            for i in range(n_tickers):
                conn.execute(
                    "INSERT INTO tahminler (ticker, tahmin_tarihi, tahmin_horizon, tahmini_getiri, model_tipi) "
                    "VALUES (?, ?, 5, ?, 'Ensemble')",
                    (f"T{i}.IS", f"{weekly_date} 19:30:00", 0.01 * (i + 1)),
                )
                if monthly:
                    conn.execute(
                        "INSERT INTO beklenen_getiriler (ticker, horizon_ay, tahmini_yillik_getiri, son_guncelleme) "
                        "VALUES (?, 12, ?, ?)",
                        (f"T{i}.IS", 0.2 + i / 100, f"{weekly_date} 20:00:00"),
                    )
            conn.execute(
                "INSERT INTO portfoy_performans (tahmin_tarihi, tahmin_horizon, portfoy_tahmini_getiri) VALUES (?, 5, 0.02)",
                (weekly_date,),
            )
            conn.commit()
        finally:
            conn.close()
        meta = market_data.collect_market_meta(src, last_job, run_url="https://github.com/o/r/actions/runs/1",
                                               updated_at=updated_at)
        dst = os.path.join(self.remote, market_sync.DB_FILE)
        market_data.export_market_db(src, dst, meta)
        if extra_sql:
            c = sqlite3.connect(dst)
            try:
                c.executescript(extra_sql)
                c.commit()
            finally:
                c.close()
            status = dict(meta)
            status["counts"] = {}
            status["db_sha256"] = market_data.file_sha256(dst)
            with open(os.path.join(self.remote, market_sync.STATUS_FILE), "w", encoding="utf-8") as f:
                json.dump(status, f)
        else:
            status = market_data.write_status(self.remote, dst, meta)
        if sha_override:
            status["db_sha256"] = sha_override
            with open(os.path.join(self.remote, market_sync.STATUS_FILE), "w", encoding="utf-8") as f:
                json.dump(status, f)
        return status

    def meta(self, key):
        conn = sqlite3.connect(self.target)
        try:
            return schema.get_meta(conn, key)
        finally:
            conn.close()

    def count(self, table):
        conn = sqlite3.connect(self.target)
        try:
            return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        except sqlite3.OperationalError:
            return 0
        finally:
            conn.close()


class TestSuccessfulSync(MarketSyncTestBase):
    def test_merge_updates_tables_and_meta(self):
        status = self.publish(weekly_date="2026-12-18")
        res = market_sync.sync_market_data()
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["status"], market_sync.STATUS_UPDATED)
        self.assertEqual(res["merged"]["tahminler"]["inserted"], 3)
        self.assertEqual(self.count("tahminler"), 3)
        self.assertEqual(self.count("beklenen_getiriler"), 3)
        self.assertEqual(self.count("portfoy_performans"), 1)
        # kullanıcı tablosuna dokunulmadı
        self.assertEqual(self.count("users"), 1)
        self.assertEqual(self.meta(market_sync.META_UPDATED_AT), status["updated_at"])
        self.assertEqual(self.meta(market_sync.META_WEEKLY_DATE), "2026-12-18")
        self.assertEqual(self.meta(market_sync.META_SHA256), status["db_sha256"])
        self.assertIsNotNone(self.meta(market_sync.META_LAST_SYNC))
        self.assertIsNone(self.meta(market_sync.META_LAST_ERROR))
        self.assertIsNone(self.meta(market_sync.META_LOCK), "kilit birakilmali")
        last = json.loads(self.meta(market_sync.META_LAST_RESULT))
        self.assertEqual(last["status"], market_sync.STATUS_UPDATED)
        # birleştirme öncesi yedek alındı (geçici DB klasöründe)
        self.assertTrue(res["backup"] and os.path.isfile(res["backup"]))
        self.assertTrue(res["backup"].startswith(os.path.join(self.tmp, "backups")))

    def test_backup_retention_and_disable(self):
        for i in range(5):
            self.publish(updated_at=_iso(datetime(2026, 12, 1, tzinfo=timezone.utc) + timedelta(hours=i)))
            self.assertTrue(market_sync.sync_market_data(force=True)["ok"])
        backups = os.listdir(os.path.join(self.tmp, "backups", "market_sync"))
        self.assertLessEqual(len([b for b in backups if b.endswith(".db")]), 3)
        with mock.patch.dict(os.environ, {"MARKET_SYNC_BACKUP": "0"}):
            res = market_sync.sync_market_data(force=True)
        self.assertTrue(res["ok"])
        self.assertIsNone(res["backup"])

    def test_get_status_after_sync(self):
        self.publish(weekly_date="2026-12-18")
        market_sync.sync_market_data()
        st = market_sync.get_status(today=date(2026, 12, 22))
        self.assertEqual(st["weekly_forecast_date"], "2026-12-18")
        self.assertEqual(st["weekly_forecast_display"], "18.12.2026")
        self.assertEqual(st["source"], "github_actions")
        self.assertEqual(st["age_days"], 4)
        self.assertFalse(st["stale"])
        self.assertTrue(market_sync.get_status(today=date(2026, 12, 27))["stale"])
        self.assertEqual(st["run_url"], "https://github.com/o/r/actions/runs/1")
        self.assertIsNone(st["last_error"])
        self.assertRegex(st["last_sync_display"], r"^\d{2}\.\d{2}\.\d{4} \d{2}:\d{2}$")
        self.assertEqual(market_sync._display_tr("2026-12-18T17:00:00Z"), "18.12.2026 20:00")

    def test_untrusted_run_url_is_dropped(self):
        status = self.publish()
        status["run_url"] = "javascript:alert(1)"
        with open(os.path.join(self.remote, market_sync.STATUS_FILE), "w", encoding="utf-8") as f:
            json.dump(status, f)
        self.assertTrue(market_sync.sync_market_data()["ok"])
        self.assertIsNone(market_sync.get_status()["run_url"])


class TestUpToDate(MarketSyncTestBase):
    def test_etag_short_circuit(self):
        self.server.etag = '"abc123"'
        self.publish()
        self.assertEqual(market_sync.sync_market_data()["status"], market_sync.STATUS_UPDATED)
        self.assertEqual(self.meta(market_sync.META_ETAG), '"abc123"')
        n_db = len(self.server.requested(market_sync.DB_FILE))
        res = market_sync.sync_market_data()
        self.assertEqual(res["status"], market_sync.STATUS_UP_TO_DATE)
        self.assertTrue(res["ok"])
        self.assertEqual(self.server.calls[-1][1].get("If-None-Match"), '"abc123"')
        self.assertEqual(len(self.server.requested(market_sync.DB_FILE)), n_db, "DB tekrar indirilmemeli")

    def test_updated_at_short_circuit_without_etag(self):
        self.publish(updated_at="2026-12-18T17:00:00Z")
        market_sync.sync_market_data()
        n_db = len(self.server.requested(market_sync.DB_FILE))
        res = market_sync.sync_market_data()
        self.assertEqual(res["status"], market_sync.STATUS_UP_TO_DATE)
        self.assertEqual(len(self.server.requested(market_sync.DB_FILE)), n_db)

    def test_older_remote_is_ignored(self):
        self.publish(updated_at="2026-12-18T17:00:00Z")
        market_sync.sync_market_data()
        self.publish(updated_at="2026-12-11T17:00:00Z", weekly_date="2026-12-11")
        res = market_sync.sync_market_data()
        self.assertEqual(res["status"], market_sync.STATUS_UP_TO_DATE)
        self.assertEqual(self.meta(market_sync.META_UPDATED_AT), "2026-12-18T17:00:00Z")

    def test_force_bypasses_checks(self):
        self.server.etag = '"e1"'
        self.publish()
        market_sync.sync_market_data()
        res = market_sync.sync_market_data(force=True)
        self.assertEqual(res["status"], market_sync.STATUS_UPDATED)
        self.assertNotIn("If-None-Match", self.server.requested(market_sync.STATUS_FILE)[-1][1])


class TestRejections(MarketSyncTestBase):
    def assert_rejected(self, res, fragment):
        self.assertFalse(res["ok"], res)
        self.assertEqual(res["status"], market_sync.STATUS_ERROR)
        self.assertIn(fragment, res["message"])
        self.assertEqual(self.count("tahminler"), 0)
        self.assertIsNone(self.meta(market_sync.META_UPDATED_AT))
        self.assertEqual(self.meta(market_sync.META_LAST_ERROR), res["message"])
        self.assertIsNone(self.meta(market_sync.META_LOCK))

    def test_sha_mismatch_rejected(self):
        self.publish(sha_override="0" * 64)
        self.assert_rejected(market_sync.sync_market_data(), "SHA-256")

    def test_forbidden_table_rejected(self):
        self.publish(extra_sql="CREATE TABLE users (id INTEGER PRIMARY KEY, email TEXT);"
                               "INSERT INTO users (email) VALUES ('sizinti@example.com');")
        self.assert_rejected(market_sync.sync_market_data(), "yasak")

    def test_too_large_rejected(self):
        self.publish()
        self.server.extra_db_headers = {"Content-Length": str(10 ** 9)}
        self.assert_rejected(market_sync.sync_market_data(), "büyük")

    def test_missing_branch_and_bad_schema(self):
        res = market_sync.sync_market_data()
        self.assertEqual(res["status"], market_sync.STATUS_ERROR)
        self.assertIn("bulunamadı", res["message"])
        status = self.publish()
        status["schema"] = 99
        with open(os.path.join(self.remote, market_sync.STATUS_FILE), "w", encoding="utf-8") as f:
            json.dump(status, f)
        self.assert_rejected(market_sync.sync_market_data(), "şema")

    def test_network_error_never_raises(self):
        import requests

        with mock.patch.object(market_sync.requests, "get", side_effect=requests.ConnectionError("x")):
            res = market_sync.sync_market_data()
        self.assertEqual(res["status"], market_sync.STATUS_ERROR)
        self.assertIn("ulaşılamadı", res["message"])

    def test_db_download_retries_transient_errors(self):
        import requests

        self.publish(weekly_date="2026-12-18")
        real_get = self.server.get
        failures = {"left": 2}

        def flaky(url, **kwargs):
            if url.endswith("/" + market_sync.DB_FILE) and failures["left"] > 0:
                failures["left"] -= 1
                raise requests.ConnectionError("baglanti koptu")
            return real_get(url, **kwargs)

        with mock.patch.object(market_sync.requests, "get", side_effect=flaky):
            res = market_sync.sync_market_data()
        self.assertTrue(res["ok"], res)
        self.assertEqual(failures["left"], 0)
        self.assertEqual(self.count("tahminler"), 3)

    def test_db_download_gives_up_after_retries(self):
        import requests

        self.publish(weekly_date="2026-12-18")
        real_get = self.server.get
        attempts = {"n": 0}

        def always_fail(url, **kwargs):
            if url.endswith("/" + market_sync.DB_FILE):
                attempts["n"] += 1
                raise requests.ConnectionError("baglanti koptu")
            return real_get(url, **kwargs)

        with mock.patch.object(market_sync.requests, "get", side_effect=always_fail):
            res = market_sync.sync_market_data()
        self.assertEqual(res["status"], market_sync.STATUS_ERROR)
        self.assertEqual(attempts["n"], 3)
        self.assertEqual(self.count("tahminler"), 0)

    def test_unexpected_exception_never_raises(self):
        self.publish()
        with mock.patch.object(market_data, "merge_market_db", side_effect=RuntimeError("boom")):
            res = market_sync.sync_market_data()
        self.assertFalse(res["ok"])
        self.assertIn("Beklenmeyen", res["message"])
        self.assertIsNone(self.meta(market_sync.META_LOCK))


class TestLeaderboardTrigger(MarketSyncTestBase):
    def test_only_on_new_weekly_date(self):
        self.publish(weekly_date="2026-12-11", updated_at="2026-12-11T17:00:00Z")
        res = market_sync.sync_market_data()
        self.assertEqual(self.leaderboard.call_count, 1)
        self.assertEqual(self.leaderboard.call_args.kwargs["end_date"], datetime(2026, 12, 11))
        self.assertTrue(res["leaderboard"]["success"])

        # aynı haftalık tarih, yeni yayın (ör. aylık iş) -> liderlik yeniden hesaplanmaz
        self.publish(weekly_date="2026-12-11", updated_at="2026-12-12T09:00:00Z", last_job="monthly", n_tickers=4)
        res = market_sync.sync_market_data()
        self.assertEqual(res["status"], market_sync.STATUS_UPDATED)
        self.assertIsNone(res["leaderboard"])
        self.assertEqual(self.leaderboard.call_count, 1)

        # yeni hafta -> tetiklenir
        self.publish(weekly_date="2026-12-18", updated_at="2026-12-18T17:00:00Z")
        market_sync.sync_market_data()
        self.assertEqual(self.leaderboard.call_count, 2)

    def test_not_triggered_when_local_already_has_that_week(self):
        conn = sqlite3.connect(self.target)
        try:
            schema.ensure_tahminler_schema(conn)
            conn.execute("INSERT INTO tahminler (ticker, tahmin_tarihi, tahmin_horizon, tahmini_getiri) "
                         "VALUES ('T0.IS', '2026-12-18 19:31:00', 5, 0.5)")
            conn.commit()
        finally:
            conn.close()
        self.publish(weekly_date="2026-12-18")
        self.assertTrue(market_sync.sync_market_data()["ok"])
        self.leaderboard.assert_not_called()

    def test_leaderboard_failure_is_not_fatal(self):
        self.leaderboard.side_effect = RuntimeError("yfinance yok")
        self.publish()
        res = market_sync.sync_market_data()
        self.assertTrue(res["ok"])
        self.assertEqual(res["status"], market_sync.STATUS_UPDATED)
        self.assertFalse(res["leaderboard"]["success"])


class TestConcurrency(MarketSyncTestBase):
    def test_single_flight_in_process(self):
        self.publish()
        self.assertTrue(market_sync._process_lock.acquire(blocking=False))
        try:
            res = market_sync.sync_market_data()
        finally:
            market_sync._process_lock.release()
        self.assertEqual(res["status"], market_sync.STATUS_BUSY)
        self.assertEqual(self.server.calls, [])

    def test_parallel_threads_merge_once(self):
        self.publish()
        gate = threading.Event()
        original = market_sync._download_db

        def slow_download(path):
            gate.wait(2)
            return original(path)

        results = []
        with mock.patch.object(market_sync, "_download_db", side_effect=slow_download):
            threads = [threading.Thread(target=lambda: results.append(market_sync.sync_market_data()))
                       for _ in range(3)]
            for t in threads:
                t.start()
            gate.set()
            for t in threads:
                t.join(10)
        statuses = sorted(r["status"] for r in results)
        self.assertEqual(statuses.count(market_sync.STATUS_UPDATED), 1, statuses)
        self.assertEqual(statuses.count(market_sync.STATUS_BUSY), 2, statuses)

    def test_cross_process_lock(self):
        self.publish()
        fresh = f"baska-host:1:abcd|{_iso(datetime.now(timezone.utc))}"
        conn = sqlite3.connect(self.target)
        try:
            schema.set_meta(conn, market_sync.META_LOCK, fresh)
            conn.commit()
        finally:
            conn.close()
        res = market_sync.sync_market_data()
        self.assertEqual(res["status"], market_sync.STATUS_BUSY)
        self.assertEqual(self.meta(market_sync.META_LOCK), fresh, "baskasinin kilidine dokunulmamali")

        stale = f"baska-host:1:abcd|{_iso(datetime.now(timezone.utc) - timedelta(hours=2))}"
        conn = sqlite3.connect(self.target)
        try:
            schema.set_meta(conn, market_sync.META_LOCK, stale)
            conn.commit()
        finally:
            conn.close()
        res = market_sync.sync_market_data()
        self.assertEqual(res["status"], market_sync.STATUS_UPDATED)
        self.assertIsNone(self.meta(market_sync.META_LOCK))


class TestScheduler(unittest.TestCase):
    def tearDown(self):
        market_sync.stop_scheduler()

    def test_disabled_under_tests(self):
        self.assertEqual(os.environ.get("MARKET_SYNC_ENABLED"), "0")
        self.assertFalse(market_sync.is_enabled())
        testing_db.import_app()
        self.assertFalse(market_sync.scheduler_running(), "app import edilince zamanlayici baslamamali")
        self.assertFalse(market_sync.start_scheduler())

    def test_starts_once_and_stops(self):
        with mock.patch.dict(os.environ, {"MARKET_SYNC_ENABLED": "1", "MARKET_SYNC_INITIAL_DELAY": "3600"}), \
                mock.patch.object(market_sync, "sync_market_data") as sync:
            self.assertTrue(market_sync.start_scheduler())
            self.assertTrue(market_sync.scheduler_running())
            self.assertFalse(market_sync.start_scheduler(), "ikinci kez baslatilmamali")
            market_sync.stop_scheduler()
            self.assertFalse(market_sync.scheduler_running())
            sync.assert_not_called()

    def test_loop_runs_sync_periodically(self):
        stop = threading.Event()
        calls = []

        def fake_sync():
            calls.append(1)
            if len(calls) >= 2:
                stop.set()

        with mock.patch.object(market_sync, "sync_market_data", side_effect=fake_sync):
            t = threading.Thread(target=market_sync._scheduler_loop, args=(stop, 0, 0.01))
            t.start()
            t.join(5)
        self.assertFalse(t.is_alive())
        self.assertEqual(len(calls), 2)

    def test_reloader_parent_skipped(self):
        env = {"MARKET_SYNC_ENABLED": "1", "FLASK_RUN_FROM_CLI": "true", "FLASK_DEBUG": "1"}
        with mock.patch.dict(os.environ, env):
            os.environ.pop("WERKZEUG_RUN_MAIN", None)
            self.assertTrue(market_sync._is_reloader_parent())
            self.assertFalse(market_sync.start_scheduler())
            os.environ["WERKZEUG_RUN_MAIN"] = "true"
            self.assertFalse(market_sync._is_reloader_parent())
        os.environ.pop("WERKZEUG_RUN_MAIN", None)


class TestWebIntegration(MarketSyncTestBase):
    @classmethod
    def setUpClass(cls):
        cls.app = testing_db.import_app()

    def setUp(self):
        super().setUp()
        self.client = self.app.test_client()

    def _login(self, admin):
        import uuid

        user = testing_db.login_test_user(self.client, email=f"ms-{uuid.uuid4().hex[:10]}@example.com")
        conn = sqlite3.connect(testing_db.TEST_DB_PATH)
        try:
            conn.execute("UPDATE users SET is_admin = ? WHERE id = ?", (1 if admin else 0, user.id))
            conn.commit()
        finally:
            conn.close()
        return user

    def _post_sync(self, csrf=True):
        data = {}
        if csrf:
            token = testing_db.csrf_headers(self.client)
            if token:
                data["csrf_token"] = next(iter(token.values()))
        return self.client.post("/admin/market-sync", data=data)

    def test_status_api_shape(self):
        r = self.client.get("/api/market_data_status")
        self.assertEqual(r.status_code, 200)
        body = r.get_json()
        for key in ("enabled", "last_sync", "updated_at", "weekly_forecast_date", "stale", "last_error"):
            self.assertIn(key, body)
        self.assertTrue(body["stale"])
        self.publish(weekly_date=date.today().strftime("%Y-%m-%d"))
        market_sync.sync_market_data()
        body = self.client.get("/api/market_data_status").get_json()
        self.assertEqual(body["weekly_forecast_date"], date.today().strftime("%Y-%m-%d"))
        self.assertFalse(body["stale"])
        self.assertEqual(body["source"], "github_actions")
        for secret in ("run_url", "last_result", "db_sha256", "etag"):
            self.assertNotIn(secret, body)
        self.assertEqual(r.headers.get("Cache-Control"), "no-store")

    def test_freshness_badge_on_pages(self):
        self.publish(weekly_date="2026-01-02", updated_at="2026-01-02T17:00:00Z")
        market_sync.sync_market_data()
        html = self.client.get("/forecast_summary").get_data(as_text=True)
        self.assertIn("forecastFreshnessBadge", html)
        self.assertIn("Tahminler: 02.01.2026 · GitHub Actions", html)
        self.assertIn('data-stale="true"', html)
        self._login(admin=False)
        r = self.client.get("/")
        self.assertEqual(r.status_code, 200)
        page = r.get_data(as_text=True)
        self.assertIn('id="weeklyFreshnessBadge"', page)
        self.assertIn("Tahminler: 02.01.2026 · GitHub Actions", page)

    def test_admin_button_access_control(self):
        # anonim -> login'e yönlendirme
        r = self._post_sync()
        self.assertIn(r.status_code, (302, 401))
        # normal kullanıcı -> 403
        self._login(admin=False)
        self.assertEqual(self._post_sync().status_code, 403)

    def test_admin_button_requires_csrf(self):
        self._login(admin=True)
        with mock.patch.object(market_sync, "sync_market_data") as sync:
            r = self._post_sync(csrf=False)
        self.assertIn(r.status_code, (400, 403))
        sync.assert_not_called()

    def test_admin_button_runs_forced_sync(self):
        self._login(admin=True)
        self.publish(weekly_date="2026-12-18")
        r = self._post_sync()
        self.assertEqual(r.status_code, 302)
        self.assertTrue(r.headers["Location"].endswith("/admin"))
        self.assertEqual(self.count("tahminler"), 3)
        page = self.client.get("/admin").get_data(as_text=True)
        self.assertIn("Tahmin verisi güncellendi", page)
        self.assertIn("market-sync-card", page)
        self.assertIn("Şimdi senkronize et", page)
        self.assertIn("18.12.2026", page)

    def test_admin_button_reports_error(self):
        self._login(admin=True)
        self.client.post("/admin/market-sync")  # CSRF'siz: reddedilir
        r = self._post_sync()  # uzakta dosya yok -> hata
        self.assertEqual(r.status_code, 302)
        page = self.client.get("/admin").get_data(as_text=True)
        self.assertIn("Senkronizasyon başarısız", page)


class TestCli(MarketSyncTestBase):
    def test_dry_run_does_not_write(self):
        from scripts import sync_market_data as cli

        self.publish()
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli.main(["--dry-run", "--json", "--quiet"])
        self.assertEqual(code, cli.EXIT_OK)
        self.assertEqual(self.count("tahminler"), 0)
        self.assertIsNone(self.meta(market_sync.META_UPDATED_AT))
        self.assertIsNone(self.meta(market_sync.META_LAST_CHECK))
        self.assertFalse(os.path.isdir(os.path.join(self.tmp, "backups")))

        buf = io.StringIO()
        with redirect_stdout(buf):
            code = cli.main(["--dry-run", "--json"])
        out = json.loads(buf.getvalue())
        self.assertEqual(out["status"], market_sync.STATUS_DRY_RUN)
        self.assertEqual(out["counts"]["tahminler"], 3)
        self.assertTrue(out["would_update"])

    def test_force_and_error_exit_codes(self):
        from scripts import sync_market_data as cli

        buf = io.StringIO()
        with redirect_stdout(buf):
            self.assertEqual(cli.main(["--quiet"]), cli.EXIT_ERROR)  # dal yok
        self.publish()
        with redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["--force", "--quiet"]), cli.EXIT_OK)
            self.assertEqual(cli.main(["--status", "--json"]), cli.EXIT_OK)
        self.assertEqual(self.count("tahminler"), 3)


if __name__ == "__main__":
    unittest.main()
