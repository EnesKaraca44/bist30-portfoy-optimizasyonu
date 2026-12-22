"""
Performans takip modülü (performance_tracker) testleri.

Eskiden bu dosya gerçek veritabanını okuyup yazan ve yfinance'e giden, hiç
assertion içermeyen manuel bir scriptti (unittest onu hiç çalıştırmıyordu).
Artık her test kendi geçici SQLite dosyasını kullanır ve yfinance mock'lanır:
çevrimdışı, hızlı ve deterministik. Manuel performans raporu için:
``python scripts/model_performance_report.py``.
"""
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import testing_db  # noqa: F401  (proje importlarindan once: gercek DB'yi korur, agi kapatir)

import performance_tracker as pt  # noqa: E402
from utils.dates import add_business_days  # noqa: E402


class _TempDbTestCase(unittest.TestCase):
    """Her test için ayrı, boş bir DB; performance_tracker.DB_NAME ona yönlendirilir."""

    def setUp(self):
        self._tmpdir = tempfile.mkdtemp(prefix="mpt_perf_")
        self.db_path = os.path.join(self._tmpdir, "perf.db")
        patcher = patch.object(pt, "DB_NAME", self.db_path)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self._rm_tmpdir)

    def _rm_tmpdir(self):
        import shutil

        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def _columns(self):
        conn = sqlite3.connect(self.db_path)
        try:
            return {row[1] for row in conn.execute("PRAGMA table_info(tahminler)")}
        finally:
            conn.close()

    def _rows(self, ticker):
        conn = sqlite3.connect(self.db_path)
        try:
            return conn.execute(
                "SELECT tahmin_tarihi, tahmin_horizon, tahmini_getiri, gerceklesen_getiri, "
                "tahmin_hatasi, model_tipi FROM tahminler WHERE ticker = ? ORDER BY tahmin_tarihi",
                (ticker,),
            ).fetchall()
        finally:
            conn.close()


class TestSetupPerformanceTables(_TempDbTestCase):
    def test_creates_table_with_all_columns(self):
        pt.setup_performance_tables()
        cols = self._columns()
        for col in (
            "ticker", "tahmin_tarihi", "tahmin_horizon", "tahmini_getiri",
            "gerceklesen_getiri", "tahmin_hatasi", "model_tipi",
            "yukselis_olasiligi", "ham_tahmini_getiri", "bias_duzeltme",
        ):
            self.assertIn(col, cols)

    def test_idempotent(self):
        pt.setup_performance_tables()
        pt.save_forecast("AKBNK.IS", "2025-01-02", 5, 0.01)
        pt.setup_performance_tables()  # ikinci çağrı veriyi silmemeli
        self.assertEqual(len(self._rows("AKBNK.IS")), 1)

    def test_migrates_old_schema(self):
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            """
            CREATE TABLE tahminler (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ticker TEXT NOT NULL, tahmin_tarihi TEXT NOT NULL,
                tahmin_horizon INTEGER NOT NULL, tahmini_getiri REAL,
                gerceklesen_getiri REAL, tahmin_hatasi REAL, model_tipi TEXT,
                UNIQUE(ticker, tahmin_tarihi, tahmin_horizon)
            )
            """
        )
        conn.execute(
            "INSERT INTO tahminler (ticker, tahmin_tarihi, tahmin_horizon, tahmini_getiri) "
            "VALUES ('GARAN.IS', '2025-01-02', 5, 0.02)"
        )
        conn.commit()
        conn.close()

        pt.setup_performance_tables()
        cols = self._columns()
        self.assertIn("yukselis_olasiligi", cols)
        self.assertIn("ham_tahmini_getiri", cols)
        self.assertIn("bias_duzeltme", cols)
        self.assertEqual(len(self._rows("GARAN.IS")), 1)


class TestSaveForecast(_TempDbTestCase):
    def setUp(self):
        super().setUp()
        pt.setup_performance_tables()

    def test_save_computes_error(self):
        pt.save_forecast("AKBNK.IS", "2025-01-02", 5, 0.02, actual_return=-0.01, model_type="ARIMA")
        row = self._rows("AKBNK.IS")[0]
        self.assertEqual(row[0], "2025-01-02")
        self.assertEqual(row[1], 5)
        self.assertAlmostEqual(row[2], 0.02)
        self.assertAlmostEqual(row[3], -0.01)
        self.assertAlmostEqual(row[4], 0.03)
        self.assertEqual(row[5], "ARIMA")

    def test_save_without_actual_leaves_null(self):
        pt.save_forecast("AKBNK.IS", "2025-01-02", 5, 0.02)
        row = self._rows("AKBNK.IS")[0]
        self.assertIsNone(row[3])
        self.assertIsNone(row[4])

    def test_save_replaces_same_key(self):
        pt.save_forecast("AKBNK.IS", "2025-01-02", 5, 0.02)
        pt.save_forecast("AKBNK.IS", "2025-01-02", 5, 0.05, model_type="Ensemble")
        rows = self._rows("AKBNK.IS")
        self.assertEqual(len(rows), 1)
        self.assertAlmostEqual(rows[0][2], 0.05)
        self.assertEqual(rows[0][5], "Ensemble")


class TestPerformanceMetrics(_TempDbTestCase):
    def setUp(self):
        super().setUp()
        pt.setup_performance_tables()

    def test_no_forecasts(self):
        m = pt.get_performance_metrics("YOK.IS")
        self.assertEqual(m["total_forecasts"], 0)
        self.assertEqual(m["valid_forecasts"], 0)
        self.assertIsNone(m["mae"])
        self.assertIsNone(m["accuracy"])

    def test_pending_forecasts_not_counted_as_valid(self):
        pt.save_forecast("AKBNK.IS", "2025-01-02", 5, 0.02)
        m = pt.get_performance_metrics("AKBNK.IS")
        self.assertEqual(m["total_forecasts"], 1)
        self.assertEqual(m["valid_forecasts"], 0)
        self.assertIsNone(m["mae"])

    def test_known_values(self):
        # (tahmin, gerçekleşen): hatalar 0.01, 0.03, 0.02, 0.02 ; yön: doğru, yanlış, doğru, yanlış
        data = [(0.02, 0.01), (0.02, -0.01), (-0.01, -0.03), (-0.01, 0.01)]
        for i, (pred, actual) in enumerate(data):
            pt.save_forecast("THYAO.IS", f"2025-01-{i + 2:02d}", 5, pred, actual_return=actual)
        pt.save_forecast("THYAO.IS", "2025-01-10", 5, 0.03)  # bekleyen, metriğe girmez

        m = pt.get_performance_metrics("THYAO.IS")
        errors = np.array([0.01, 0.03, 0.02, 0.02])
        self.assertEqual(m["total_forecasts"], 5)
        self.assertEqual(m["valid_forecasts"], 4)
        self.assertAlmostEqual(m["mae"], errors.mean(), places=9)
        self.assertAlmostEqual(m["rmse"], float(np.sqrt((errors ** 2).mean())), places=9)
        self.assertAlmostEqual(m["accuracy"], 0.5, places=9)
        self.assertAlmostEqual(m["direction_accuracy"], m["accuracy"])

    def test_date_filter(self):
        pt.save_forecast("THYAO.IS", "2025-01-02", 5, 0.02, actual_return=0.01)
        pt.save_forecast("THYAO.IS", "2025-02-03", 5, 0.02, actual_return=-0.01)
        m = pt.get_performance_metrics("THYAO.IS", start_date="2025-02-01")
        self.assertEqual(m["valid_forecasts"], 1)
        self.assertAlmostEqual(m["accuracy"], 0.0)


class TestHorizonStatus(unittest.TestCase):
    def test_past_forecast_ready(self):
        status = pt.check_horizon_status("AKBNK.IS", "2025-01-02", 5)
        self.assertTrue(status["ready"])
        self.assertEqual(status["days_remaining"], 0)

    def test_future_forecast_not_ready(self):
        future = (datetime.now() + timedelta(days=30)).date().isoformat()
        status = pt.check_horizon_status("AKBNK.IS", future, 5)
        self.assertFalse(status["ready"])
        self.assertGreater(status["days_remaining"], 0)
        self.assertIn("message", status)


class TestBackfillActuals(_TempDbTestCase):
    """backfill_actuals_for_ticker: yfinance mock'lanır, gerçekleşen getiri elle doğrulanır."""

    def setUp(self):
        super().setUp()
        pt.setup_performance_tables()
        today = datetime.now().date()
        idx = pd.bdate_range(today - timedelta(days=80), today)
        rng = np.random.default_rng(11)
        self.prices = pd.Series(100 * np.cumprod(1 + rng.normal(0, 0.01, len(idx))), index=idx)

    def _fake_download(self, *args, **kwargs):
        return pd.DataFrame({"Close": self.prices})

    def test_fills_matured_forecast(self):
        today = datetime.now().date()
        forecast_date = pd.bdate_range(end=today - timedelta(days=14), periods=1)[0].date()
        target_date = add_business_days(forecast_date, 5)
        self.assertLessEqual(target_date, today)
        pt.save_forecast("AKBNK.IS", forecast_date.isoformat(), 5, 0.01)

        with patch.object(pt.yf, "download", side_effect=self._fake_download) as mock_dl:
            updated = pt.backfill_actuals_for_ticker("AKBNK.IS", horizon_days=5, lookback_days=30)

        mock_dl.assert_called_once()
        self.assertEqual(updated, 1)
        expected = float(self.prices.loc[pd.Timestamp(target_date)] / self.prices.loc[pd.Timestamp(forecast_date)] - 1)
        row = self._rows("AKBNK.IS")[0]
        self.assertAlmostEqual(row[3], expected, places=9)
        self.assertAlmostEqual(row[4], abs(expected - 0.01), places=9)

    def test_skips_immature_forecast(self):
        today = datetime.now().date()
        pt.save_forecast("AKBNK.IS", today.isoformat(), 5, 0.01)
        with patch.object(pt.yf, "download", side_effect=self._fake_download) as mock_dl:
            updated = pt.backfill_actuals_for_ticker("AKBNK.IS", horizon_days=5, lookback_days=30)
        self.assertEqual(updated, 0)
        mock_dl.assert_not_called()  # vadesi dolmamış tahmin için fiyat çekilmemeli
        self.assertIsNone(self._rows("AKBNK.IS")[0][3])

    def test_no_price_data_returns_zero(self):
        today = datetime.now().date()
        forecast_date = pd.bdate_range(end=today - timedelta(days=14), periods=1)[0].date()
        pt.save_forecast("AKBNK.IS", forecast_date.isoformat(), 5, 0.01)
        with patch.object(pt.yf, "download", return_value=pd.DataFrame({"Close": pd.Series(dtype=float)})):
            updated = pt.backfill_actuals_for_ticker("AKBNK.IS", horizon_days=5, lookback_days=30)
        self.assertEqual(updated, 0)
        self.assertIsNone(self._rows("AKBNK.IS")[0][3])


if __name__ == "__main__":
    unittest.main(verbosity=2)
