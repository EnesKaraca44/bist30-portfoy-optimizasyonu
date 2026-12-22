"""market_data.py, scripts/export_market_data.py ve scripts/run_market_jobs.py testleri.

GitHub Actions model isleri yalnizca piyasa verisi yayinlar: kisisel tablolarin asla
paketlenmedigi, birlestirmenin yerel veriyi ezmedigi ve islerin bos veri
yayinlamadigi burada dogrulanir. Tamamen cevrimdisi (isler mock'lanir).
"""
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from datetime import date, datetime
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import testing_db  # noqa: F401  (proje importlarindan once: gercek DB'yi korur, agi kapatir)

import market_data as md  # noqa: E402
import portfolio_performance_tracker as ppt  # noqa: E402
from db import schema  # noqa: E402
from scripts import export_market_data, run_market_jobs  # noqa: E402

TICKERS = [f"T{i:02d}.IS" for i in range(30)]


def make_app_db(path, with_personal=True):
    """Uygulamanin kurulum fonksiyonlariyla piyasa tablolari + (istege bagli) kisisel tablolar."""
    conn = sqlite3.connect(path)
    try:
        schema.ensure_tahminler_schema(conn)  # app_meta da olusur
        schema.ensure_beklenen_getiriler_horizon_schema(conn)
        if with_personal:
            conn.execute("CREATE TABLE users (id INTEGER PRIMARY KEY AUTOINCREMENT, email TEXT, password_hash TEXT)")
            conn.execute("INSERT INTO users (email, password_hash) VALUES ('gizli@example.com', '$2b$12$hash')")
            conn.execute("CREATE TABLE user_portfolios (id INTEGER PRIMARY KEY, user_id INTEGER, ticker TEXT)")
            conn.execute("INSERT INTO user_portfolios (user_id, ticker) VALUES (1, 'AKBNK.IS')")
            conn.execute("CREATE TABLE leaderboard (id INTEGER PRIMARY KEY, user_id INTEGER, score REAL)")
            conn.execute("CREATE TABLE duygu_analizi (id INTEGER PRIMARY KEY, metin TEXT)")
        conn.commit()
    finally:
        conn.close()
    with patch.object(ppt, "DB_NAME", path):
        ppt.setup_portfolio_performance_table()


def add_tahmin(path, ticker, tarih, getiri, gercek=None, horizon=5, lstm=None):
    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT INTO tahminler (ticker, tahmin_tarihi, tahmin_horizon, tahmini_getiri, "
        "gerceklesen_getiri, model_tipi, lstm_tahmini_getiri) VALUES (?, ?, ?, ?, ?, 'ARIMA+BL', ?)",
        (ticker, tarih, horizon, getiri, gercek, lstm),
    )
    conn.commit()
    conn.close()


def add_portfoy(path, tarih, tahmin, gercek=None):
    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT INTO portfoy_performans (tahmin_tarihi, tahmin_horizon, portfoy_tahmini_getiri, "
        "portfoy_gerceklesen_getiri, portfoy_agirliklari) VALUES (?, 5, ?, ?, '{}')",
        (tarih, tahmin, gercek),
    )
    conn.commit()
    conn.close()


def add_beklenen(path, ticker, horizon, getiri, bl=0.01, zaman="2026-11-27 19:40:00"):
    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT OR REPLACE INTO beklenen_getiriler (ticker, horizon_ay, tahmini_donem_getiri, "
        "tahmini_yillik_getiri, tahmini_yillik_risk, tahmini_bl_getiri, son_guncelleme) "
        "VALUES (?, ?, ?, ?, 0.3, ?, ?)",
        (ticker, horizon, getiri, getiri * 12 / horizon, bl, zaman),
    )
    conn.commit()
    conn.close()


def query(path, sql, params=()):
    conn = sqlite3.connect(path)
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def tables(path):
    return {r[0] for r in query(path, "SELECT name FROM sqlite_master WHERE type='table'")}


class _TmpDirCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="mpt_market_test_")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def p(self, *parts):
        return os.path.join(self.tmp, *parts)

    def seeded_source(self, name="app.db"):
        path = self.p(name)
        make_app_db(path)
        add_tahmin(path, "AKBNK.IS", "2026-12-18T19:31:00", 0.02, gercek=0.015, lstm=0.03)
        add_tahmin(path, "GARAN.IS", "2026-12-18T19:31:00", -0.01)
        add_portfoy(path, "2026-12-18T19:35:00", 0.012)
        add_beklenen(path, "AKBNK.IS", 1, 0.05)
        add_beklenen(path, "AKBNK.IS", 12, 0.40)
        return path


class ExportValidateTests(_TmpDirCase):
    def test_export_contains_only_market_tables(self):
        src = self.seeded_source()
        before = md.file_sha256(src)
        dst = self.p("out", md.MARKET_DB_FILENAME)
        meta = md.collect_market_meta(src, "seed")
        counts = md.export_market_db(src, dst, meta)

        self.assertEqual(counts, {"tahminler": 2, "portfoy_performans": 1, "beklenen_getiriler": 2})
        self.assertEqual(md.file_sha256(src), before, "kaynak DB degismemeli")
        self.assertTrue(tables(dst) <= set(md.MARKET_TABLES) | {"market_meta", "sqlite_sequence"})
        for forbidden in ("users", "user_portfolios", "leaderboard", "app_meta", "duygu_analizi"):
            self.assertNotIn(forbidden, tables(dst))
        with open(dst, "rb") as f:
            raw = f.read()
        self.assertNotIn(b"gizli@example.com", raw)
        self.assertNotIn(b"$2b$12$hash", raw)
        self.assertEqual(md.validate_market_db(dst), counts)
        # Ayni CREATE TABLE sql'i (kolonlar dahil) korunur
        src_sql = query(src, "SELECT sql FROM sqlite_master WHERE name='tahminler'")[0][0]
        dst_sql = query(dst, "SELECT sql FROM sqlite_master WHERE name='tahminler'")[0][0]
        self.assertEqual(src_sql, dst_sql)
        self.assertEqual(
            query(dst, "SELECT lstm_tahmini_getiri, gerceklesen_getiri FROM tahminler WHERE ticker='AKBNK.IS'"),
            [(0.03, 0.015)],
        )

    def test_market_meta_mirrors_status_keys(self):
        src = self.seeded_source()
        dst = self.p(md.MARKET_DB_FILENAME)
        meta = md.collect_market_meta(src, "seed", run_url="https://example.invalid/run/1")
        md.export_market_db(src, dst, meta)
        stored = md.read_market_meta(dst)
        self.assertEqual(stored["schema"], 1)
        self.assertEqual(stored["last_job"], "seed")
        self.assertEqual(stored["weekly_forecast_date"], "2026-12-18")
        self.assertEqual(stored["monthly_updated_at"], "2026-11-27T19:40:00+03:00")
        self.assertEqual(stored["counts"]["tahminler"], 2)
        self.assertEqual(stored["run_url"], "https://example.invalid/run/1")
        self.assertNotIn("db_sha256", stored)

    def test_export_overwrites_existing_destination(self):
        src = self.seeded_source()
        dst = self.p(md.MARKET_DB_FILENAME)
        md.export_market_db(src, dst, md.collect_market_meta(src, "seed"))
        add_tahmin(src, "THYAO.IS", "2026-12-18T19:31:00", 0.01)
        counts = md.export_market_db(src, dst, md.collect_market_meta(src, "weekly"))
        self.assertEqual(counts["tahminler"], 3)
        self.assertFalse(os.path.exists(dst + ".tmp"))

    def test_export_requires_market_tables(self):
        src = self.p("eksik.db")
        conn = sqlite3.connect(src)
        conn.execute("CREATE TABLE users (id INTEGER PRIMARY KEY)")
        conn.commit()
        conn.close()
        with self.assertRaises(md.MarketDataError):
            md.export_market_db(src, self.p("x.db"), {"last_job": "seed"})
        self.assertFalse(os.path.exists(self.p("x.db")))

    def _valid_export(self):
        src = self.seeded_source()
        dst = self.p(md.MARKET_DB_FILENAME)
        md.export_market_db(src, dst, md.collect_market_meta(src, "seed"))
        return dst

    def test_validate_rejects_forbidden_tables(self):
        for table in md.FORBIDDEN_TABLES:
            with self.subTest(table=table):
                dst = self._valid_export()
                conn = sqlite3.connect(dst)
                conn.execute(f'CREATE TABLE "{table}" (x TEXT)')
                conn.commit()
                conn.close()
                with self.assertRaisesRegex(md.MarketDataError, "yasak"):
                    md.validate_market_db(dst)
                shutil.rmtree(self.tmp)
                os.makedirs(self.tmp)

    def test_validate_rejects_unknown_table_view_and_trigger(self):
        statements = {
            "bilinmeyen": "CREATE TABLE notlar (x TEXT)",
            "view": "CREATE VIEW v AS SELECT * FROM tahminler",
            "trigger": "CREATE TRIGGER trg AFTER INSERT ON tahminler BEGIN SELECT 1; END",
        }
        for label, sql in statements.items():
            with self.subTest(label=label):
                dst = self._valid_export()
                conn = sqlite3.connect(dst)
                conn.execute(sql)
                conn.commit()
                conn.close()
                with self.assertRaises(md.MarketDataError):
                    md.validate_market_db(dst)
                shutil.rmtree(self.tmp)
                os.makedirs(self.tmp)

    def test_validate_rejects_missing_market_table(self):
        dst = self._valid_export()
        conn = sqlite3.connect(dst)
        conn.execute("DROP TABLE beklenen_getiriler")
        conn.commit()
        conn.close()
        with self.assertRaisesRegex(md.MarketDataError, "eksik"):
            md.validate_market_db(dst)

    def test_validate_rejects_garbage_and_missing_file(self):
        bad = self.p("bozuk.db")
        with open(bad, "wb") as f:
            f.write(b"bu bir sqlite dosyasi degil" * 100)
        with self.assertRaises(md.MarketDataError):
            md.validate_market_db(bad)
        with self.assertRaises(md.MarketDataError):
            md.validate_market_db(self.p("yok.db"))

    def test_write_and_verify_status(self):
        dst = self._valid_export()
        meta = md.collect_market_meta(dst, "weekly", run_url=None)
        status = md.write_status(self.tmp, dst, meta)
        self.assertEqual(set(status), set(md.STATUS_KEYS))
        with open(self.p(md.STATUS_FILENAME), encoding="utf-8") as f:
            on_disk = json.load(f)
        self.assertEqual(on_disk, status)
        self.assertEqual(status["db_sha256"], md.file_sha256(dst))
        self.assertEqual(status["counts"], md.validate_market_db(dst))
        self.assertEqual(status["last_job"], "weekly")
        self.assertTrue(status["updated_at"].endswith("+00:00"))
        md.verify_status(self.p(md.STATUS_FILENAME), dst)

        # DB degisirse durum.json artik tutarsiz
        add_tahmin(dst, "SISE.IS", "2026-12-18T19:31:00", 0.01)
        with self.assertRaises(md.MarketDataError):
            md.verify_status(self.p(md.STATUS_FILENAME), dst)

    def test_write_status_rejects_invalid_job(self):
        dst = self._valid_export()
        with self.assertRaises(md.MarketDataError):
            md.write_status(self.tmp, dst, {"last_job": "gunluk"})

    def test_content_digest_ignores_meta_and_ids(self):
        src = self.seeded_source()
        a, b = self.p("a.db"), self.p("b.db")
        md.export_market_db(src, a, md.collect_market_meta(src, "seed"))
        md.export_market_db(src, b, md.collect_market_meta(src, "weekly", run_url="x"))
        self.assertEqual(md.market_content_digest(a), md.market_content_digest(b))
        add_beklenen(src, "AKBNK.IS", 3, 0.1)
        md.export_market_db(src, b, md.collect_market_meta(src, "weekly"))
        self.assertNotEqual(md.market_content_digest(a), md.market_content_digest(b))

    def test_export_cli(self):
        src = self.seeded_source()
        out = self.p("seed")
        with patch("sys.stdout"):
            code = export_market_data.main(["--src", src, "--out", out, "--job", "seed"])
        self.assertEqual(code, 0)
        md.verify_status(os.path.join(out, md.STATUS_FILENAME), os.path.join(out, md.MARKET_DB_FILENAME))
        with patch("sys.stderr"):
            self.assertEqual(export_market_data.main(["--src", self.p("yok.db"), "--out", out]), 2)

    def test_validate_cli(self):
        dst = self._valid_export()
        md.write_status(self.tmp, dst, md.collect_market_meta(dst, "seed"))
        with patch("sys.stdout"):
            self.assertEqual(md._main(["validate", dst, "--status", self.p(md.STATUS_FILENAME)]), 0)
        conn = sqlite3.connect(dst)
        conn.execute("CREATE TABLE users (x)")
        conn.commit()
        conn.close()
        with patch("sys.stderr"):
            self.assertEqual(md._main(["validate", dst]), 1)


class MergeTests(_TmpDirCase):
    def _source(self):
        """Actions'in urettigi piyasa paketi."""
        work = self.p("work.db")
        make_app_db(work, with_personal=False)
        # mevcut satir: yerelde gerceklesen dolu, kaynakta NULL; tahmini_getiri degismis
        add_tahmin(work, "AKBNK.IS", "2026-12-11T19:31:00", 0.025, gercek=None, lstm=0.02)
        # yeni satir
        add_tahmin(work, "AKBNK.IS", "2026-12-18T19:31:00", 0.01)
        # ayni satir (degisiklik yok)
        add_tahmin(work, "GARAN.IS", "2026-12-11T19:31:00", -0.01, gercek=-0.02)
        add_portfoy(work, "2026-12-11T19:35:00", 0.02, gercek=None)
        add_portfoy(work, "2026-12-18T19:35:00", 0.01)
        add_beklenen(work, "AKBNK.IS", 1, 0.07, bl=None, zaman="2026-12-25 19:50:00")
        add_beklenen(work, "AKBNK.IS", 3, 0.12, zaman="2026-12-25 19:50:00")
        src = self.p("pkg", md.MARKET_DB_FILENAME)
        md.export_market_db(work, src, md.collect_market_meta(work, "weekly+monthly"))
        return src

    def _target(self):
        tgt = self.p("app.db")
        make_app_db(tgt)
        add_tahmin(tgt, "AKBNK.IS", "2026-12-11T19:31:00", 0.02, gercek=0.031)
        add_tahmin(tgt, "GARAN.IS", "2026-12-11T19:31:00", -0.01, gercek=-0.02)
        add_tahmin(tgt, "YEREL.IS", "2026-12-04T10:00:00", 0.05)  # sadece yerelde
        add_portfoy(tgt, "2026-12-11T19:35:00", 0.02, gercek=0.018)
        add_beklenen(tgt, "AKBNK.IS", 1, 0.05, bl=0.04)
        add_beklenen(tgt, "AKBNK.IS", 12, 0.40)
        return tgt

    def test_merge_upserts_and_preserves_local_non_null(self):
        src, tgt = self._source(), self._target()
        users_before = query(tgt, "SELECT * FROM users")
        meta_before = query(tgt, "SELECT * FROM app_meta ORDER BY key")

        result = md.merge_market_db(src, tgt)

        self.assertEqual(result["tahminler"], {"inserted": 1, "updated": 1})
        self.assertEqual(result["portfoy_performans"], {"inserted": 1, "updated": 0})
        self.assertEqual(result["beklenen_getiriler"], {"inserted": 1, "updated": 1})

        row = query(
            tgt,
            "SELECT tahmini_getiri, gerceklesen_getiri, lstm_tahmini_getiri FROM tahminler "
            "WHERE ticker='AKBNK.IS' AND tahmin_tarihi='2026-12-11T19:31:00'",
        )
        self.assertEqual(row, [(0.025, 0.031, 0.02)], "yerel gerceklesen_getiri NULL ile ezilmemeli")
        self.assertEqual(
            query(tgt, "SELECT portfoy_gerceklesen_getiri FROM portfoy_performans "
                       "WHERE tahmin_tarihi='2026-12-11T19:35:00'"),
            [(0.018,)],
        )
        # beklenen_getiriler: kaynak kazanir (NULL dahil)
        self.assertEqual(
            query(tgt, "SELECT tahmini_donem_getiri, tahmini_bl_getiri, son_guncelleme FROM beklenen_getiriler "
                       "WHERE ticker='AKBNK.IS' AND horizon_ay=1"),
            [(0.07, None, "2026-12-25 19:50:00")],
        )
        # yalnizca yerelde olan satirlar silinmez
        self.assertEqual(query(tgt, "SELECT COUNT(*) FROM tahminler WHERE ticker='YEREL.IS'"), [(1,)])
        self.assertEqual(query(tgt, "SELECT COUNT(*) FROM beklenen_getiriler WHERE horizon_ay=12"), [(1,)])
        self.assertEqual(query(tgt, "SELECT COUNT(*) FROM tahminler"), [(4,)])
        # diger tablolara dokunulmaz
        self.assertEqual(query(tgt, "SELECT * FROM users"), users_before)
        self.assertEqual(query(tgt, "SELECT * FROM app_meta ORDER BY key"), meta_before)

    def test_merge_is_idempotent(self):
        src, tgt = self._source(), self._target()
        md.merge_market_db(src, tgt)
        snapshot = query(tgt, "SELECT * FROM tahminler ORDER BY id")
        again = md.merge_market_db(src, tgt)
        for table in md.MARKET_TABLES:
            self.assertEqual(again[table], {"inserted": 0, "updated": 0}, table)
        self.assertEqual(query(tgt, "SELECT * FROM tahminler ORDER BY id"), snapshot)

    def test_merge_creates_missing_tables_in_empty_target(self):
        src = self._source()
        tgt = self.p("bos.db")
        sqlite3.connect(tgt).close()
        result = md.merge_market_db(src, tgt)
        self.assertEqual(result["tahminler"], {"inserted": 3, "updated": 0})
        self.assertEqual(result["portfoy_performans"], {"inserted": 2, "updated": 0})
        self.assertEqual(result["beklenen_getiriler"], {"inserted": 2, "updated": 0})
        self.assertTrue(set(md.MARKET_TABLES) <= tables(tgt))

    def test_merge_adds_missing_component_columns(self):
        src = self._source()
        tgt = self.p("eski.db")
        conn = sqlite3.connect(tgt)
        conn.execute(
            "CREATE TABLE tahminler (id INTEGER PRIMARY KEY AUTOINCREMENT, ticker TEXT NOT NULL, "
            "tahmin_tarihi TEXT NOT NULL, tahmin_horizon INTEGER NOT NULL, tahmini_getiri REAL, "
            "gerceklesen_getiri REAL, tahmin_hatasi REAL, model_tipi TEXT, "
            "UNIQUE(ticker, tahmin_tarihi, tahmin_horizon))"
        )
        conn.commit()
        conn.close()
        md.merge_market_db(src, tgt)
        cols = {r[1] for r in query(tgt, "PRAGMA table_info(tahminler)")}
        self.assertTrue(set(schema.TAHMINLER_COMPONENT_COLUMNS) <= cols)
        self.assertEqual(
            query(tgt, "SELECT lstm_tahmini_getiri FROM tahminler WHERE tahmin_tarihi='2026-12-11T19:31:00' "
                       "AND ticker='AKBNK.IS'"),
            [(0.02,)],
        )

    def test_merge_only_common_columns(self):
        """Kaynakta hedefin bilmedigi bir kolon varsa yok sayilir."""
        work = self.p("w2.db")
        make_app_db(work, with_personal=False)
        conn = sqlite3.connect(work)
        conn.execute("ALTER TABLE tahminler ADD COLUMN gelecek_kolon REAL")
        conn.execute("INSERT INTO tahminler (ticker, tahmin_tarihi, tahmin_horizon, tahmini_getiri, gelecek_kolon) "
                     "VALUES ('AKBNK.IS', '2026-12-18T19:31:00', 5, 0.01, 9.9)")
        conn.commit()
        conn.close()
        src = self.p("pkg2.db")
        md.export_market_db(work, src, md.collect_market_meta(work, "weekly"))
        tgt = self._target()
        result = md.merge_market_db(src, tgt)
        self.assertEqual(result["tahminler"]["inserted"], 1)
        self.assertNotIn("gelecek_kolon", {r[1] for r in query(tgt, "PRAGMA table_info(tahminler)")})

    def test_merge_rejects_forbidden_source_without_touching_target(self):
        src, tgt = self._source(), self._target()
        conn = sqlite3.connect(src)
        conn.execute("CREATE TABLE users (email TEXT)")
        conn.commit()
        conn.close()
        before = md.file_sha256(tgt)
        with self.assertRaises(md.MarketDataError):
            md.merge_market_db(src, tgt)
        self.assertEqual(md.file_sha256(tgt), before)

    def test_merge_rolls_back_on_error(self):
        src, tgt = self._source(), self._target()
        before = query(tgt, "SELECT * FROM tahminler ORDER BY id")
        original = md._merge_table

        def failing(src_conn, tgt_conn, table, keep_target_non_null):
            if table == "beklenen_getiriler":
                raise RuntimeError("yapay hata")
            return original(src_conn, tgt_conn, table, keep_target_non_null)

        with patch.object(md, "_merge_table", side_effect=failing):
            with self.assertRaises(RuntimeError):
                md.merge_market_db(src, tgt)
        self.assertEqual(query(tgt, "SELECT * FROM tahminler ORDER BY id"), before)


class DateHelperTests(unittest.TestCase):
    def test_last_friday_of_month(self):
        cases = {
            date(2026, 7, 31): True,    # ay Cuma gunu bitiyor
            date(2026, 7, 24): False,
            date(2026, 12, 25): True,   # Aralik: sonraki Cuma yeni yilda
            date(2026, 12, 18): False,
            date(2026, 12, 31): False,  # Persembe
            date(2036, 2, 29): True,    # artik yil Subat 29 Cuma
            date(2036, 2, 22): False,
            date(2028, 2, 25): True,    # artik yil, 29 Subat Sali
            date(2027, 2, 26): True,    # artik olmayan Subat
            date(2026, 12, 22): False,  # Sali
            date(2026, 10, 30): True,
        }
        for d, expected in cases.items():
            with self.subTest(d=d):
                self.assertEqual(md.is_last_friday_of_month(d), expected)
        self.assertTrue(md.is_last_friday_of_month(datetime(2026, 7, 31, 19, 30)))
        with self.assertRaises(TypeError):
            md.is_last_friday_of_month("2026-07-31")

    def test_istanbul_today(self):
        today = md.istanbul_today()
        self.assertIsInstance(today, date)
        self.assertNotIsInstance(today, datetime)
        self.assertEqual(md.istanbul_now().utcoffset().total_seconds(), 3 * 3600)


class RunMarketJobsTests(_TmpDirCase):
    LAST_FRIDAY = date(2026, 12, 25)
    OTHER_FRIDAY = date(2026, 12, 18)

    def test_select_jobs(self):
        sj = run_market_jobs.select_jobs
        self.assertEqual(sj("auto", self.LAST_FRIDAY), (True, True))
        self.assertEqual(sj("auto", self.OTHER_FRIDAY), (True, False))
        self.assertEqual(sj("weekly", self.LAST_FRIDAY), (True, False))
        self.assertEqual(sj("monthly", self.OTHER_FRIDAY), (False, True))
        self.assertEqual(sj("both", self.OTHER_FRIDAY), (True, True))
        with self.assertRaises(ValueError):
            sj("gunluk", self.OTHER_FRIDAY)

    def _work_db(self):
        work = self.p("work.db")
        make_app_db(work)  # kisisel tablolar bile olsa paket temiz olmali
        add_tahmin(work, "AKBNK.IS", "2026-12-11T19:31:00", 0.02)
        add_portfoy(work, "2026-12-11T19:35:00", 0.01)
        add_beklenen(work, "AKBNK.IS", 1, 0.05, zaman="2026-11-27 19:40:00")
        return work

    def _fake_weekly(self, work, n=len(TICKERS), portfolio=True):
        def _run():
            now = datetime.now().isoformat()
            for t in TICKERS[:n]:
                add_tahmin(work, t, now, 0.01)
            if portfolio:
                add_portfoy(work, now, 0.01)
            return {t: {"return": 0.01} for t in TICKERS[:n]}
        return MagicMock(side_effect=_run)

    def _fake_monthly(self, work, n=len(TICKERS)):
        def _run():
            stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            for t in TICKERS[:n]:
                for h in (1, 3, 6, 12):
                    add_beklenen(work, t, h, 0.02 * h, zaman=stamp)
        return MagicMock(side_effect=_run)

    def _main(self, job, work, out, today, weekly=None, monthly=None, extra=()):
        argv = ["--db", work, "--job", job, "--out", out, "--min-tickers", "15", *extra]
        env = {k: v for k, v in os.environ.items() if k != "GITHUB_STEP_SUMMARY"}
        with patch.dict(os.environ, env, clear=True), patch("sys.stdout"), patch("sys.stderr"):
            return run_market_jobs.main(argv, weekly_fn=weekly, monthly_fn=monthly, today=today)

    def test_auto_on_regular_friday_runs_weekly_only(self):
        work, out = self._work_db(), self.p("market-data")
        weekly, monthly = self._fake_weekly(work), self._fake_monthly(work)
        code = self._main("auto", work, out, self.OTHER_FRIDAY, weekly, monthly)
        self.assertEqual(code, run_market_jobs.EXIT_OK)
        weekly.assert_called_once()
        monthly.assert_not_called()
        status = md.verify_status(os.path.join(out, md.STATUS_FILENAME), os.path.join(out, md.MARKET_DB_FILENAME))
        self.assertEqual(status["last_job"], "weekly")
        self.assertEqual(status["weekly_forecast_date"], datetime.now().strftime("%Y-%m-%d"))
        self.assertEqual(status["counts"]["tahminler"], 31)
        self.assertNotIn("users", tables(os.path.join(out, md.MARKET_DB_FILENAME)))
        self.assertEqual(os.environ.get("MPT_DB_PATH"), testing_db.TEST_DB_PATH, "env sizmamali")

    def test_auto_on_last_friday_runs_both(self):
        work, out = self._work_db(), self.p("market-data")
        weekly, monthly = self._fake_weekly(work), self._fake_monthly(work)
        code = self._main("auto", work, out, self.LAST_FRIDAY, weekly, monthly)
        self.assertEqual(code, run_market_jobs.EXIT_OK)
        weekly.assert_called_once()
        monthly.assert_called_once()
        with open(os.path.join(out, md.STATUS_FILENAME), encoding="utf-8") as f:
            status = json.load(f)
        self.assertEqual(status["last_job"], "weekly+monthly")
        self.assertEqual(status["counts"]["beklenen_getiriler"], 1 + 30 * 4)

    def test_partial_success_publishes_successful_job(self):
        work, out = self._work_db(), self.p("market-data")
        weekly = self._fake_weekly(work)
        monthly = MagicMock(side_effect=RuntimeError("yfinance bos dondu"))
        code = self._main("both", work, out, self.OTHER_FRIDAY, weekly, monthly)
        self.assertEqual(code, run_market_jobs.EXIT_PARTIAL)
        with open(os.path.join(out, md.STATUS_FILENAME), encoding="utf-8") as f:
            self.assertEqual(json.load(f)["last_job"], "weekly")

    def test_empty_weekly_result_fails_without_output(self):
        work, out = self._work_db(), self.p("market-data")
        code = self._main("weekly", work, out, self.OTHER_FRIDAY, MagicMock(return_value={}), None)
        self.assertEqual(code, run_market_jobs.EXIT_FAILED)
        self.assertFalse(os.path.exists(out))

    def test_too_few_tickers_fails(self):
        work, out = self._work_db(), self.p("market-data")
        code = self._main("weekly", work, out, self.OTHER_FRIDAY, self._fake_weekly(work, n=5), None)
        self.assertEqual(code, run_market_jobs.EXIT_FAILED)
        self.assertFalse(os.path.exists(out))

    def test_monthly_without_updates_fails(self):
        work, out = self._work_db(), self.p("market-data")
        code = self._main("monthly", work, out, self.OTHER_FRIDAY, None, MagicMock(return_value=None))
        self.assertEqual(code, run_market_jobs.EXIT_FAILED)
        self.assertFalse(os.path.exists(out))

    def test_unchanged_content_leaves_files_untouched(self):
        work, out = self._work_db(), self.p("market-data")
        self.assertEqual(self._main("weekly", work, out, self.OTHER_FRIDAY, self._fake_weekly(work)), 0)
        status_path = os.path.join(out, md.STATUS_FILENAME)
        with open(status_path, "rb") as f:
            first = f.read()
        db_sha = md.file_sha256(os.path.join(out, md.MARKET_DB_FILENAME))
        # Is "basarili" ama veri ayni (ayni gun yeniden calisma, ayni sonuc)
        noop = MagicMock(return_value={t: {"return": 0.01} for t in TICKERS})
        self.assertEqual(self._main("weekly", work, out, self.OTHER_FRIDAY, noop), 0)
        with open(status_path, "rb") as f:
            self.assertEqual(f.read(), first)
        self.assertEqual(md.file_sha256(os.path.join(out, md.MARKET_DB_FILENAME)), db_sha)

    def test_missing_db_is_usage_error(self):
        code = self._main("weekly", self.p("yok.db"), self.p("out"), self.OTHER_FRIDAY, MagicMock(), None)
        self.assertEqual(code, run_market_jobs.EXIT_USAGE)

    def test_step_summary_written(self):
        work, out = self._work_db(), self.p("market-data")
        summary = self.p("summary.md")
        argv = ["--db", work, "--job", "weekly", "--out", out]
        with patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": summary}), patch("sys.stdout"):
            code = run_market_jobs.main(argv, weekly_fn=self._fake_weekly(work), today=self.OTHER_FRIDAY)
        self.assertEqual(code, 0)
        with open(summary, encoding="utf-8") as f:
            text = f.read()
        self.assertIn("weekly_forecast_date", text)
        self.assertIn("tahminler", text)


class SkipLeaderboardTests(unittest.TestCase):
    def _run_job(self, env_value):
        import model_selector
        import performance_tracker
        import portfolio_vs_ai_scorer
        import weekly_forecast

        scorer = MagicMock(return_value={"success": True, "users_scored": 0})
        env = {"MPT_SKIP_LEADERBOARD": env_value} if env_value is not None else {}
        clean = {k: v for k, v in os.environ.items() if k != "MPT_SKIP_LEADERBOARD"}
        clean.update(env)
        with patch.dict(os.environ, clean, clear=True), \
                patch.object(ppt, "backfill_portfolio_performance", return_value=0), \
                patch.object(performance_tracker, "backfill_actuals_for_ticker", return_value=0), \
                patch.object(weekly_forecast, "forecast_weekly_returns",
                             return_value={"AKBNK.IS": {"return": 0.01, "model": "ARIMA"}}), \
                patch.object(weekly_forecast, "save_weekly_forecasts"), \
                patch.object(ppt, "calculate_portfolio_forecast", return_value=None), \
                patch.object(model_selector, "generate_model_performance_report", return_value=None), \
                patch.object(portfolio_vs_ai_scorer, "run_leaderboard_scoring", scorer), \
                patch("sys.stdout"):
            weekly_forecast.run_weekly_forecast_job(use_lstm=False)
        return scorer

    def test_leaderboard_skipped_when_flag_set(self):
        self._run_job("1").assert_not_called()

    def test_leaderboard_runs_by_default(self):
        self._run_job(None).assert_called_once()
        self._run_job("0").assert_called_once()


if __name__ == "__main__":
    unittest.main()
