"""Tahmin ozetindeki otomatik portfoy tahmini (karne) blogu testleri."""
import os
import sqlite3
import sys
import unittest
from datetime import datetime
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import testing_db  # noqa: F401  (proje importlarindan once)

TEST_TICKERS = [f"ZZTST{i}.IS" for i in range(6)]


class TestAutoPortfolio(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = testing_db.import_app()
        from config import DB_PATH
        cls.db = DB_PATH

    def setUp(self):
        self.client = self.app.test_client()
        testing_db.login_test_user(self.client, email="karne-auto@example.com")
        self.stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with sqlite3.connect(self.db) as conn:
            for t in TEST_TICKERS:
                conn.execute(
                    "INSERT OR REPLACE INTO tahminler (ticker, tahmin_tarihi, tahmin_horizon, tahmini_getiri, yukselis_olasiligi) "
                    "VALUES (?, ?, 5, 0.01, 0.6)", (t, self.stamp))
            # bu haftanin portfoy tahminlerini gecici olarak kenara al
            self.saved = conn.execute(
                "SELECT * FROM portfoy_performans WHERE tahmin_tarihi >= date('now','weekday 0','-6 days')").fetchall()
            conn.execute("DELETE FROM portfoy_performans WHERE tahmin_tarihi >= date('now','weekday 0','-6 days')")

    def tearDown(self):
        with sqlite3.connect(self.db) as conn:
            conn.execute(f"DELETE FROM tahminler WHERE ticker IN ({','.join('?' * len(TEST_TICKERS))})", TEST_TICKERS)
            cols = [r[1] for r in conn.execute("PRAGMA table_info(portfoy_performans)")]
            for row in self.saved:
                conn.execute(f"INSERT OR REPLACE INTO portfoy_performans ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})", row)

    def _call(self):
        fake = {"predicted_return": 0.012, "weights": {TEST_TICKERS[0]: 1.0},
                "var_95": 0.05, "portfolio_vol": 0.03, "probability_up": 0.6}
        with mock.patch("portfolio_performance_tracker.calculate_portfolio_forecast", return_value=fake) as calc, \
                mock.patch("portfolio_performance_tracker.save_portfolio_forecast") as save:
            r = self.client.get("/api/forecast_summary")
        return r, calc, save

    def test_creates_portfolio_forecast_when_missing(self):
        r, calc, save = self._call()
        self.assertLess(r.status_code, 500)
        calc.assert_called_once()
        self.assertGreaterEqual(len(calc.call_args.kwargs["forecasts_dict"]), 5)
        save.assert_called_once()

    def test_skips_when_portfolio_forecast_exists(self):
        with sqlite3.connect(self.db) as conn:
            conn.execute("INSERT INTO portfoy_performans (tahmin_tarihi, tahmin_horizon, portfoy_tahmini_getiri) VALUES (?, 5, 0.01)",
                         (self.stamp,))
        try:
            r, calc, save = self._call()
            self.assertLess(r.status_code, 500)
            calc.assert_not_called()
            save.assert_not_called()
        finally:
            with sqlite3.connect(self.db) as conn:
                conn.execute("DELETE FROM portfoy_performans WHERE tahmin_tarihi = ?", (self.stamp,))


if __name__ == "__main__":
    unittest.main()
