"""
Model bazlı (bileşen) tahmin kaydı ve model seçimi testleri.

- tahminler şema migrasyonu (bileşen kolonları, app_meta sürümü, idempotent)
- save_forecast / save_weekly_forecasts bileşen tahminlerini yazar
- backfill gerçekleşen getiriyi bir kez doldurur (ensemble tahmini NULL olsa da)
- model_selector: ARIMA / LSTM / Ensemble metrikleri bileşen kolonlarından
- calculate_model_weights: büzülme (shrinkage), sınırlar ve 50/50 geri dönüş
- check_horizon_status ile backfill'in iş günü tutarlılığı
- lstm_forecast TensorFlow olmadan import edilebilir; TF varsa kayıtlı model ile tahmin
"""
import importlib.util
import os
import pickle
import shutil
import sqlite3
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta
from unittest.mock import patch

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import testing_db  # noqa: F401  (proje importlarindan once: gercek DB'yi korur, agi kapatir)

import model_selector as ms  # noqa: E402
import performance_tracker as pt  # noqa: E402
import weekly_forecast as wf  # noqa: E402
from db import schema  # noqa: E402
from utils.dates import add_business_days  # noqa: E402

_V1_TAHMINLER_DDL = """
    CREATE TABLE tahminler (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ticker TEXT NOT NULL, tahmin_tarihi TEXT NOT NULL,
        tahmin_horizon INTEGER NOT NULL, tahmini_getiri REAL,
        gerceklesen_getiri REAL, tahmin_hatasi REAL, model_tipi TEXT,
        yukselis_olasiligi REAL, ham_tahmini_getiri REAL, bias_duzeltme REAL,
        UNIQUE(ticker, tahmin_tarihi, tahmin_horizon)
    )
"""


class _TempDb(unittest.TestCase):
    """Her test için boş geçici DB; ilgili modüllerin DB_NAME'i ona yönlendirilir."""

    def setUp(self):
        self._tmpdir = tempfile.mkdtemp(prefix="mpt_model_sel_")
        self.addCleanup(shutil.rmtree, self._tmpdir, True)
        self.db_path = os.path.join(self._tmpdir, "model_sel.db")
        for mod in (pt, ms, wf):
            p = patch.object(mod, "DB_NAME", self.db_path)
            p.start()
            self.addCleanup(p.stop)

    def connect(self):
        return sqlite3.connect(self.db_path)

    def columns(self):
        conn = self.connect()
        try:
            return schema.table_columns(conn, "tahminler")
        finally:
            conn.close()

    def meta(self, key):
        conn = self.connect()
        try:
            return schema.get_meta(conn, key)
        finally:
            conn.close()

    def insert(self, ticker, day, actual=None, ensemble=None, arima=None, bl=None, lstm=None,
               model="ARIMA+BL+LSTM", horizon=5):
        conn = self.connect()
        try:
            conn.execute(
                "INSERT INTO tahminler (ticker, tahmin_tarihi, tahmin_horizon, tahmini_getiri, "
                "gerceklesen_getiri, model_tipi, arima_tahmini_getiri, bl_tahmini_getiri, "
                "lstm_tahmini_getiri) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (ticker, day, horizon, ensemble, actual, model, arima, bl, lstm),
            )
            conn.commit()
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# 1) Şema migrasyonu
# ---------------------------------------------------------------------------

class TestTahminlerMigration(_TempDb):
    def test_fresh_setup_has_component_columns_and_version(self):
        pt.setup_performance_tables()
        cols = self.columns()
        for col in schema.TAHMINLER_COMPONENT_COLUMNS:
            self.assertIn(col, cols)
        self.assertEqual(self.meta(schema.TAHMINLER_SCHEMA_KEY), schema.TAHMINLER_SCHEMA_VERSION)

    def test_old_schema_upgraded_without_data_loss(self):
        conn = self.connect()
        conn.execute(_V1_TAHMINLER_DDL)
        conn.execute(
            "INSERT INTO tahminler (ticker, tahmin_tarihi, tahmin_horizon, tahmini_getiri, "
            "gerceklesen_getiri, model_tipi) VALUES ('GARAN.IS', '2025-01-02', 5, 0.02, 0.01, 'ARIMA+BL')"
        )
        conn.commit()
        added = schema.ensure_tahminler_schema(conn)
        self.assertEqual(sorted(added), sorted(schema.TAHMINLER_COMPONENT_COLUMNS))
        row = conn.execute(
            "SELECT tahmini_getiri, gerceklesen_getiri, arima_tahmini_getiri, "
            "bl_tahmini_getiri, lstm_tahmini_getiri FROM tahminler"
        ).fetchone()
        conn.close()
        self.assertEqual(row[:2], (0.02, 0.01))
        self.assertEqual(row[2:], (None, None, None))  # eski satırlar için bileşen uydurulmaz
        self.assertEqual(self.meta(schema.TAHMINLER_SCHEMA_KEY), schema.TAHMINLER_SCHEMA_VERSION)

    def test_migration_idempotent(self):
        pt.setup_performance_tables()
        pt.save_forecast("AKBNK.IS", "2025-01-02", 5, 0.01, arima_return=0.02)
        before = self.columns()
        conn = self.connect()
        try:
            self.assertEqual(schema.ensure_tahminler_schema(conn), [])
            self.assertEqual(schema.ensure_tahminler_schema(conn), [])
        finally:
            conn.close()
        pt.setup_performance_tables()
        self.assertEqual(self.columns(), before)
        conn = self.connect()
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM tahminler").fetchone()[0], 1)
        finally:
            conn.close()

    def test_very_old_schema_gets_all_optional_columns(self):
        conn = self.connect()
        conn.execute(
            "CREATE TABLE tahminler (id INTEGER PRIMARY KEY AUTOINCREMENT, ticker TEXT NOT NULL, "
            "tahmin_tarihi TEXT NOT NULL, tahmin_horizon INTEGER NOT NULL, tahmini_getiri REAL, "
            "gerceklesen_getiri REAL, tahmin_hatasi REAL, model_tipi TEXT, "
            "UNIQUE(ticker, tahmin_tarihi, tahmin_horizon))"
        )
        conn.commit()
        conn.close()
        pt.setup_performance_tables()
        cols = self.columns()
        for col in schema.TAHMINLER_OPTIONAL_COLUMNS:
            self.assertIn(col, cols)


# ---------------------------------------------------------------------------
# 2) Bileşen tahminlerinin kaydı
# ---------------------------------------------------------------------------

class TestComponentSaving(_TempDb):
    def _row(self, ticker):
        conn = self.connect()
        try:
            return conn.execute(
                "SELECT tahmini_getiri, model_tipi, arima_tahmini_getiri, bl_tahmini_getiri, "
                "lstm_tahmini_getiri FROM tahminler WHERE ticker = ?",
                (ticker,),
            ).fetchall()
        finally:
            conn.close()

    def test_save_forecast_stores_components(self):
        pt.setup_performance_tables()
        pt.save_forecast("AKBNK.IS", "2025-01-02", 5, 0.015, model_type="ARIMA+BL+LSTM",
                         arima_return=0.02, bl_return=0.012, lstm_return=0.018)
        rows = self._row("AKBNK.IS")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0], (0.015, "ARIMA+BL+LSTM", 0.02, 0.012, 0.018))

    def test_save_forecast_nan_component_is_null(self):
        pt.setup_performance_tables()
        pt.save_forecast("AKBNK.IS", "2025-01-02", 5, 0.01, arima_return=float("nan"),
                         lstm_return=None, bl_return=np.float64(0.005))
        self.assertEqual(self._row("AKBNK.IS")[0][2:], (None, 0.005, None))

    def test_save_forecast_on_old_schema_migrates(self):
        conn = self.connect()
        conn.execute(_V1_TAHMINLER_DDL)
        conn.commit()
        conn.close()
        pt.save_forecast("AKBNK.IS", "2025-01-02", 5, 0.01, arima_return=0.02)
        self.assertAlmostEqual(self._row("AKBNK.IS")[0][2], 0.02)

    def test_weekly_save_inserts_and_updates_components(self):
        forecasts = {
            "AKBNK.IS": {
                "return": 0.011, "raw_return": 0.012, "bias_correction": -0.001,
                "model": "ARIMA+BL+LSTM", "prob_up": 0.6,
                "arima_return": 0.02, "bl_return": 0.01, "lstm_return": 0.015,
            },
            "GARAN.IS": {  # LSTM kullanılmadı -> lstm kolonu NULL
                "return": -0.004, "model": "ARIMA+BL", "prob_up": 0.45,
                "arima_return": -0.006, "bl_return": -0.003, "lstm_return": None,
            },
            "_market_regime": {"regime": "bull"},
        }
        wf.save_weekly_forecasts(forecasts)
        self.assertEqual(self._row("AKBNK.IS")[0], (0.011, "ARIMA+BL+LSTM", 0.02, 0.01, 0.015))
        self.assertEqual(self._row("GARAN.IS")[0][2:], (-0.006, -0.003, None))

        # Aynı gün ikinci koşu: yeni satır eklenmez, bileşenler güncellenir
        forecasts["AKBNK.IS"].update({"return": 0.009, "arima_return": 0.03, "lstm_return": 0.001})
        wf.save_weekly_forecasts(forecasts)
        rows = self._row("AKBNK.IS")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0], (0.009, "ARIMA+BL+LSTM", 0.03, 0.01, 0.001))

    def test_weekly_pipeline_carries_components_to_db(self):
        """forecast_weekly_returns -> save_weekly_forecasts: bileşenler uçtan uca yazılır."""
        tickers = ["AKBNK.IS", "GARAN.IS", "THYAO.IS", "SISE.IS", "TUPRS.IS"]  # pipeline >= 5 hisse ister
        idx = pd.bdate_range(end=pd.Timestamp.today().normalize(), periods=300)
        rng = np.random.default_rng(5)
        prices = pd.DataFrame(
            {t: 100 * np.cumprod(1 + rng.normal(0.0005, 0.015, len(idx))) for t in tickers}, index=idx,
        )
        arima_vals = {"AKBNK.IS": 0.02, "GARAN.IS": -0.01, "THYAO.IS": 0.005,
                      "SISE.IS": 0.0, "TUPRS.IS": -0.004}
        lstm_annual = 0.30
        lstm_weekly = (1 + lstm_annual) ** (5 / 252) - 1

        with patch.object(wf, "BIST30", tickers), \
                patch.object(wf, "_download_bist_prices", return_value=prices), \
                patch.object(wf, "get_arima_forecast", side_effect=lambda s, **k: arima_vals[k["ticker"]]), \
                patch.object(wf, "get_garch_risk", return_value=0.04), \
                patch.object(wf, "apply_black_litterman_weekly",
                             side_effect=lambda views, *a, **k: {t: v * 0.5 for t, v in views.items()}), \
                patch.object(wf, "apply_bias_correction", side_effect=lambda t, r: (r, None)), \
                patch.object(wf, "detect_market_regime_from_panel",
                             return_value={"regime": "bull", "confidence": 0.9}), \
                patch.object(wf, "USE_MACRO_FEATURES", False), \
                patch.object(wf, "LSTM_AVAILABLE", True), \
                patch.object(wf, "forecast_lstm", return_value=lstm_annual, create=True):
            forecasts = wf.forecast_weekly_returns(use_lstm=True)
            forecasts.pop("_market_regime")
            wf.save_weekly_forecasts(forecasts)

        for t in tickers:
            self.assertAlmostEqual(forecasts[t]["lstm_return"], lstm_weekly, places=12)
            total, model, arima, bl, lstm = self._row(t)[0]
            self.assertAlmostEqual(arima, arima_vals[t])
            self.assertAlmostEqual(bl, arima_vals[t] * 0.5)
            self.assertAlmostEqual(lstm, lstm_weekly)
            self.assertIn("LSTM", model)
            # Veri yok -> 50/50 ensemble (rejim: bull -> değişmez)
            self.assertAlmostEqual(total, 0.5 * bl + 0.5 * lstm, places=9)


# ---------------------------------------------------------------------------
# 3) Backfill: gerçekleşen getiri bir kez doldurulur
# ---------------------------------------------------------------------------

class TestBackfillWithComponents(_TempDb):
    def setUp(self):
        super().setUp()
        pt.setup_performance_tables()
        today = datetime.now().date()
        idx = pd.bdate_range(today - timedelta(days=80), today)
        rng = np.random.default_rng(3)
        self.prices = pd.Series(100 * np.cumprod(1 + rng.normal(0, 0.01, len(idx))), index=idx)
        self.forecast_date = pd.bdate_range(end=today - timedelta(days=14), periods=1)[0].date()
        self.target = add_business_days(self.forecast_date, 5)

    def _download(self, *a, **k):
        return pd.DataFrame({"Close": self.prices})

    def test_fills_once_and_component_errors_follow(self):
        pt.save_forecast("AKBNK.IS", self.forecast_date.isoformat(), 5, 0.01,
                         arima_return=0.02, bl_return=0.012, lstm_return=-0.01)
        with patch.object(pt.yf, "download", side_effect=self._download) as dl:
            self.assertEqual(pt.backfill_actuals_for_ticker("AKBNK.IS", 5, 30), 1)
            # İkinci koşu: zaten dolu -> fiyat bile çekilmez, değer değişmez
            self.assertEqual(pt.backfill_actuals_for_ticker("AKBNK.IS", 5, 30), 0)
        self.assertEqual(dl.call_count, 1)

        expected = float(self.prices.loc[pd.Timestamp(self.target)]
                         / self.prices.loc[pd.Timestamp(self.forecast_date)] - 1)
        df = ms.get_recent_component_forecasts("AKBNK.IS")
        self.assertEqual(len(df), 1)
        self.assertAlmostEqual(df.loc[0, "gerceklesen_getiri"], expected, places=12)
        # Model bazlı hata = |gerçekleşen - bileşen tahmini|
        self.assertAlmostEqual(abs(expected - df.loc[0, "lstm_tahmini_getiri"]),
                               abs(expected + 0.01), places=12)

    def test_null_ensemble_still_gets_actual(self):
        pt.save_forecast("AKBNK.IS", self.forecast_date.isoformat(), 5, None,
                         arima_return=0.02, lstm_return=0.01)
        with patch.object(pt.yf, "download", side_effect=self._download):
            self.assertEqual(pt.backfill_actuals_for_ticker("AKBNK.IS", 5, 30), 1)
        conn = self.connect()
        try:
            actual, err = conn.execute(
                "SELECT gerceklesen_getiri, tahmin_hatasi FROM tahminler"
            ).fetchone()
        finally:
            conn.close()
        self.assertIsNotNone(actual)
        self.assertIsNone(err)


# ---------------------------------------------------------------------------
# 4) Model bazlı metrikler
# ---------------------------------------------------------------------------

def _day(i):
    return (date(2025, 1, 1) + timedelta(days=i)).isoformat()


class TestComponentMetrics(_TempDb):
    def setUp(self):
        super().setUp()
        pt.setup_performance_tables()

    def test_metrics_from_component_columns(self):
        actual = [0.01, -0.02, 0.03, -0.01, 0.02, 0.01]
        arima = [0.02, 0.01, 0.01, -0.02, 0.00, 0.03]   # yön: D, Y, D, D, Y(0>0 False vs True), D
        lstm = [0.01, -0.02, 0.03, -0.01, 0.02, 0.01]   # mükemmel
        ens = [0.015, -0.005, 0.02, -0.015, 0.01, 0.02]
        for i in range(6):
            self.insert("AKBNK.IS", _day(i), actual=actual[i], ensemble=ens[i],
                        arima=arima[i], bl=arima[i], lstm=lstm[i])
        # Bileşensiz eski satırlar ve gerçekleşmemiş satırlar dışarıda kalmalı
        for i in range(6, 12):
            self.insert("AKBNK.IS", _day(i), actual=0.5, ensemble=-0.5, model="ARIMA+BL")
        self.insert("AKBNK.IS", _day(20), actual=None, ensemble=0.01, arima=0.9, lstm=0.9)

        perf = ms.calculate_component_performance("AKBNK.IS")
        a, act = np.array(arima), np.array(actual)
        self.assertEqual(perf["ARIMA"]["count"], 6)
        self.assertAlmostEqual(perf["ARIMA"]["mae"], float(np.abs(act - a).mean()), places=12)
        self.assertAlmostEqual(perf["ARIMA"]["direction_accuracy"], float(((a > 0) == (act > 0)).mean()))
        self.assertAlmostEqual(perf["LSTM"]["mae"], 0.0, places=12)
        self.assertAlmostEqual(perf["LSTM"]["direction_accuracy"], 1.0)
        self.assertAlmostEqual(perf["Ensemble"]["mae"], float(np.abs(act - np.array(ens)).mean()), places=12)
        self.assertTrue(all(perf[m]["available"] for m in ("ARIMA", "BL", "LSTM", "Ensemble")))
        # Aile adıyla çağrılan eski API de aynı sonuçları verir
        self.assertEqual(ms.calculate_model_family_performance("AKBNK.IS")["LSTM"]["count"], 6)

    def test_insufficient_data_is_nan_not_zero(self):
        for i in range(ms.MIN_FORECASTS_FOR_METRICS - 1):
            self.insert("AKBNK.IS", _day(i), actual=0.01, ensemble=0.01, arima=0.01, lstm=0.01)
        perf = ms.calculate_component_performance("AKBNK.IS")
        for name in ("ARIMA", "LSTM", "Ensemble"):
            self.assertFalse(perf[name]["available"])
            self.assertTrue(np.isnan(perf[name]["mae"]))
            self.assertTrue(np.isnan(perf[name]["direction_accuracy"]))
            self.assertEqual(perf[name]["count"], ms.MIN_FORECASTS_FOR_METRICS - 1)

    def test_lookback_limits_to_latest_rows(self):
        for i in range(30):
            self.insert("AKBNK.IS", _day(i), actual=0.01, ensemble=0.01, arima=0.01, lstm=0.01)
        perf = ms.calculate_component_performance("AKBNK.IS", lookback_forecasts=20)
        self.assertEqual(perf["ARIMA"]["count"], 20)

    def test_missing_columns_returns_no_data(self):
        conn = self.connect()
        conn.execute("DROP TABLE tahminler")
        conn.execute(_V1_TAHMINLER_DDL)
        conn.commit()
        conn.close()
        perf = ms.calculate_component_performance("AKBNK.IS")
        self.assertFalse(perf["ARIMA"]["available"])
        self.assertEqual(ms.calculate_model_weights("AKBNK.IS"), {"arima": 0.5, "lstm": 0.5})

    def test_report_columns(self):
        for i in range(8):
            self.insert("AKBNK.IS", _day(i), actual=0.01 * (-1) ** i, ensemble=0.005,
                        arima=0.01, bl=0.01, lstm=0.01 * (-1) ** i)
        report = ms.generate_model_performance_report(["AKBNK.IS", "GARAN.IS"])
        akbnk = report.set_index("ticker").loc["AKBNK.IS"]
        garan = report.set_index("ticker").loc["GARAN.IS"]
        self.assertEqual(akbnk["lstm_count"], 8)
        self.assertEqual(akbnk["lowest_mae_model"], "LSTM")
        self.assertEqual(akbnk["weight_source"], "performance")
        self.assertGreater(akbnk["lstm_weight"], 0.5)
        self.assertTrue(np.isnan(garan["ensemble_direction_acc"]))
        self.assertEqual(garan["lowest_mae_model"], "veri yok")
        self.assertEqual(garan["weight_source"], "default")


# ---------------------------------------------------------------------------
# 5) Ağırlıklar: büzülme, sınırlar, geri dönüş
# ---------------------------------------------------------------------------

class TestModelWeights(_TempDb):
    def setUp(self):
        super().setUp()
        pt.setup_performance_tables()

    def _fill(self, n, ticker="AKBNK.IS", arima_err=0.02, lstm_err=0.01):
        for i in range(n):
            actual = 0.01 if i % 2 == 0 else -0.01
            self.insert(ticker, _day(i), actual=actual, ensemble=actual,
                        arima=actual + arima_err, bl=actual + arima_err, lstm=actual + lstm_err)

    def test_no_data_fallback(self):
        self.assertEqual(ms.calculate_model_weights("YOK.IS"), {"arima": 0.5, "lstm": 0.5})
        detail = ms.calculate_model_weights_detail("YOK.IS")
        self.assertEqual(detail["source"], "default")
        self.assertEqual(detail["n"], 0)

    def test_below_minimum_fallback(self):
        self._fill(ms.MIN_FORECASTS_FOR_METRICS - 1)
        self.assertEqual(ms.calculate_model_weights("AKBNK.IS"), {"arima": 0.5, "lstm": 0.5})

    def test_unpaired_rows_not_used(self):
        # LSTM bileşeni olmayan (sadece ARIMA) satırlar eşleştirilmiş örneğe girmez
        for i in range(10):
            self.insert("AKBNK.IS", _day(i), actual=0.01, ensemble=0.01, arima=0.0, bl=0.0)
        detail = ms.calculate_model_weights_detail("AKBNK.IS")
        self.assertEqual(detail["n"], 0)
        self.assertEqual(detail["source"], "default")

    def test_inverse_mae_with_shrinkage(self):
        self._fill(20, arima_err=0.02, lstm_err=0.01)
        detail = ms.calculate_model_weights_detail("AKBNK.IS", lookback_forecasts=20, method="inverse_mae")
        raw = (1 / (0.02 + 1e-6)) / (1 / (0.02 + 1e-6) + 1 / (0.01 + 1e-6))
        lam = 20 / (20 + ms.WEIGHT_SHRINKAGE_K)
        self.assertEqual(detail["n"], 20)
        self.assertAlmostEqual(detail["raw_arima"], raw, places=9)
        self.assertAlmostEqual(detail["arima"], 0.5 + lam * (raw - 0.5), places=9)
        self.assertAlmostEqual(detail["arima"] + detail["lstm"], 1.0, places=12)
        self.assertLess(detail["arima"], 0.5)  # LSTM daha isabetli -> daha fazla ağırlık

    def test_small_sample_shrinks_more(self):
        self._fill(6, ticker="AZ.IS")
        self._fill(20, ticker="COK.IS")
        w_small = ms.calculate_model_weights("AZ.IS")["lstm"]
        w_large = ms.calculate_model_weights("COK.IS")["lstm"]
        self.assertGreater(w_small, 0.5)
        self.assertGreater(w_large, w_small)

    def test_bl_column_preferred_over_raw_arima(self):
        # Ham ARIMA çok kötü ama ensemble'a giren BL görüşü LSTM kadar iyi -> ~50/50
        for i in range(20):
            actual = 0.01 if i % 2 == 0 else -0.01
            self.insert("AKBNK.IS", _day(i), actual=actual, ensemble=actual,
                        arima=actual + 0.2, bl=actual + 0.01, lstm=actual - 0.01)
        w = ms.calculate_model_weights("AKBNK.IS")
        self.assertAlmostEqual(w["arima"], 0.5, places=6)

    def test_clipped_to_bounds_and_best_model(self):
        self._fill(200, arima_err=0.05, lstm_err=0.0)
        w = ms.calculate_model_weights("AKBNK.IS", lookback_forecasts=200)
        self.assertAlmostEqual(w["lstm"], ms.MAX_MODEL_WEIGHT, places=9)
        self.assertAlmostEqual(w["arima"], ms.MIN_MODEL_WEIGHT, places=9)
        best, weight = ms.get_best_model_for_ticker("AKBNK.IS", lookback_forecasts=200, threshold=0.7)
        self.assertEqual((best, weight), ("LSTM", 1.0))

    def test_direction_methods(self):
        self._fill(20, arima_err=-0.02, lstm_err=0.005)  # ARIMA yönü hep "aşağı": %50 doğru
        w_dir = ms.calculate_model_weights("AKBNK.IS", method="direction_accuracy")
        w_dw = ms.calculate_model_weights("AKBNK.IS", method="direction_weighted")
        self.assertGreater(w_dir["lstm"], 0.5)
        self.assertGreater(w_dw["lstm"], 0.5)

    def test_equal_models_stay_balanced_and_ensemble(self):
        self._fill(20, arima_err=0.01, lstm_err=-0.01)
        self.assertAlmostEqual(ms.calculate_model_weights("AKBNK.IS")["arima"], 0.5, places=6)
        self.assertEqual(ms.get_best_model_for_ticker("AKBNK.IS")[0], "Ensemble")

    def test_shrink_weight_helper(self):
        self.assertEqual(ms.shrink_weight(0.9, 0), 0.5)
        self.assertAlmostEqual(ms.shrink_weight(0.9, ms.WEIGHT_SHRINKAGE_K), 0.7)


# ---------------------------------------------------------------------------
# 6) Horizon: iş günü tutarlılığı
# ---------------------------------------------------------------------------

class TestHorizonBusinessDays(unittest.TestCase):
    def test_friday_forecast_targets_next_friday(self):
        # 2025-01-03 Cuma; +5 iş günü = 2025-01-10 Cuma (takvimle 7 gün)
        status = pt.check_horizon_status("AKBNK.IS", "2025-01-03", 5, today=date(2025, 1, 6))
        self.assertFalse(status["ready"])
        self.assertEqual(status["target_date"], "2025-01-10")
        self.assertEqual(status["days_remaining"], 4)  # Sal, Çar, Per, Cum
        self.assertIn("4 işlem günü", status["message"])

    def test_calendar_days_would_differ(self):
        # Takvim günüyle hedef 2025-01-08 olurdu ve 2025-01-08'de "hazır" denirdi
        status = pt.check_horizon_status("AKBNK.IS", "2025-01-03", 5, today=date(2025, 1, 8))
        self.assertFalse(status["ready"])
        self.assertEqual(status["days_remaining"], 2)

    def test_weekend_before_target(self):
        # Hedef Pazartesi 2025-01-13 (Çarşamba 2025-01-06 + 5 iş günü); bugün Cumartesi
        status = pt.check_horizon_status("AKBNK.IS", "2025-01-06", 5, today=date(2025, 1, 11))
        self.assertEqual(status["target_date"], "2025-01-13")
        self.assertFalse(status["ready"])
        self.assertEqual(status["days_remaining"], 1)

    def test_ready_on_target_day(self):
        status = pt.check_horizon_status("AKBNK.IS", "2025-01-03", 5, today=date(2025, 1, 10))
        self.assertTrue(status["ready"])
        self.assertEqual(status["days_remaining"], 0)

    def test_consistent_with_backfill_target(self):
        # check_horizon_status "hazır" <=> backfill'in kullandığı hedef tarih <= bugün
        start = date(2025, 3, 1)
        for offset in range(14):
            fdate = start + timedelta(days=offset)
            for today_off in range(0, 12):
                today = fdate + timedelta(days=today_off)
                status = pt.check_horizon_status("X.IS", fdate.isoformat(), 5, today=today)
                self.assertEqual(status["ready"], add_business_days(fdate, 5) <= today)
                if not status["ready"]:
                    self.assertGreater(status["days_remaining"], 0)

    def test_iso_datetime_input(self):
        status = pt.check_horizon_status("X.IS", "2025-01-03T10:15:00.123456", 5, today=date(2025, 1, 10))
        self.assertTrue(status["ready"])


# ---------------------------------------------------------------------------
# 7) LSTM: TensorFlow olmadan import ve gerçek model duman testi
# ---------------------------------------------------------------------------

_LSTM_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "lstm_forecast.py")


def _load_lstm_without_tensorflow():
    blocked = {name: None for name in ("tensorflow", "tensorflow.keras", "tensorflow.keras.models",
                                       "tensorflow.keras.layers")}
    spec = importlib.util.spec_from_file_location("lstm_forecast_notf_test", _LSTM_PATH)
    module = importlib.util.module_from_spec(spec)
    with patch.dict(sys.modules, blocked):
        with patch("logging.Logger.warning"):
            spec.loader.exec_module(module)
    return module


class TestLstmWithoutTensorflow(unittest.TestCase):
    def test_module_imports_and_disables_lstm(self):
        mod = _load_lstm_without_tensorflow()
        self.assertFalse(mod.TF_AVAILABLE)
        self.assertFalse(mod.LSTM_AVAILABLE)
        self.assertIsNotNone(mod.TF_IMPORT_ERROR)
        self.assertAlmostEqual(mod.ensemble_forecast(0.02, 0.04, 0.5, 0.5), 0.03)

    def test_forecast_lstm_falls_back_to_mean(self):
        mod = _load_lstm_without_tensorflow()
        series = pd.Series([0.001] * 300)
        with patch.object(mod, "train_lstm_model", side_effect=AssertionError("egitim cagrilmamali")):
            period = mod.forecast_lstm(series, forecast_days=5, ticker="X.IS", return_period=True)
        self.assertAlmostEqual(period, (1.001 ** 5) - 1, places=9)


class TestLstmRealModelSmoke(unittest.TestCase):
    TICKER = "AKBNK.IS"

    @testing_db.requires_tensorflow
    def test_saved_model_loads_and_predicts(self):
        import lstm_forecast as lf
        from config import LSTM_MODELS_DIR

        src_model = os.path.join(LSTM_MODELS_DIR, f"{self.TICKER}_model.keras")
        src_scaler = os.path.join(LSTM_MODELS_DIR, f"{self.TICKER}_scaler.pkl")
        if not (os.path.isfile(src_model) and os.path.isfile(src_scaler)):
            self.skipTest("Kayitli LSTM modeli bulunamadi")
        self.assertTrue(lf.LSTM_AVAILABLE)

        # Gerçek model klasörüne dokunmamak için kopyala; meta'yı taze yaz (yeniden eğitim olmasın)
        tmp = tempfile.mkdtemp(prefix="mpt_lstm_smoke_")
        self.addCleanup(shutil.rmtree, tmp, True)
        shutil.copy2(src_model, os.path.join(tmp, os.path.basename(src_model)))
        shutil.copy2(src_scaler, os.path.join(tmp, os.path.basename(src_scaler)))
        with open(os.path.join(tmp, f"{self.TICKER}_meta.pkl"), "wb") as f:
            pickle.dump({"train_date": datetime.now(), "ticker": self.TICKER}, f)

        rng = np.random.default_rng(42)
        idx = pd.bdate_range("2024-01-01", periods=400)
        returns = pd.Series(rng.normal(0.0005, 0.015, len(idx)), index=idx, name=self.TICKER)
        prices = 100 * (1 + returns).cumprod()

        with patch.object(lf, "MODELS_DIR", tmp), \
                patch.dict(lf._MODEL_CACHE, clear=True), patch.dict(lf._SCALER_CACHE, clear=True), \
                patch.object(lf, "train_lstm_model", side_effect=AssertionError("egitim cagrilmamali")), \
                patch("warnings.warn"):
            model, scaler = lf.load_lstm_model(self.TICKER)
            self.assertIsNotNone(model)
            x = np.asarray(rng.random((1,) + tuple(model.input_shape[1:])), dtype="float32")
            out = model.predict(x, verbose=0)
            self.assertEqual(out.shape, (1, 1))
            self.assertTrue(np.isfinite(out).all())

            # forecast_lstm hata yutup ortalamaya düşerse test bunu yakalasın: modelin
            # gerçekten çağrıldığını doğrula
            with patch.object(model, "predict", wraps=model.predict) as spy:
                period = lf.forecast_lstm(returns, forecast_days=5, ticker=self.TICKER, prices=prices,
                                          use_features=True, return_period=True)
            self.assertGreater(spy.call_count, 0)
        self.assertTrue(np.isfinite(period))
        self.assertLess(abs(period), 0.5)


if __name__ == "__main__":
    unittest.main(verbosity=2)
