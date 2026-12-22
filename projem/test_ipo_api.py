"""Faz 2 — IPO API entegrasyon testleri."""
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import testing_db  # noqa: F401  (proje importlarindan once: gercek DB'yi korur, agi kapatir)


class TestIpoApi(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = testing_db.import_app()
        cls.client = cls.app.test_client()
        # /api/predict_ipo login + CSRF ister: gecici DB'de test kullanicisi ile giris yap
        testing_db.login_test_user(cls.client, email="ipo-api-test@example.com")
        cls.headers = testing_db.csrf_headers(cls.client)

    def _post_predict(self, payload, headers=None, client=None):
        return (client or self.client).post(
            "/api/predict_ipo",
            json=payload,
            headers=self.headers if headers is None else headers,
        )

    def test_upcoming_ipos(self):
        r = self.client.get("/api/upcoming_ipos")
        self.assertEqual(r.status_code, 200)
        data = r.get_json()
        self.assertIn("ipos", data)
        self.assertIn("updated_at", data)
        if data["ipos"]:
            ipo = data["ipos"][0]
            self.assertIn("size_mln", ipo)
            self.assertIn("sector", ipo)

    def test_active_ipos_alias(self):
        r = self.client.get("/api/active_ipos")
        self.assertEqual(r.status_code, 200)
        self.assertIsInstance(r.get_json(), list)

    def test_ipo_history(self):
        r = self.client.get("/api/ipo_history?limit=5")
        self.assertEqual(r.status_code, 200)
        data = r.get_json()
        self.assertGreaterEqual(len(data["records"]), 5)

    def test_predict_ipo_manual(self):
        r = self._post_predict({"size_mln": 4824, "inst_ratio": 15, "discount": 20, "sector": "Perakende"})
        self.assertEqual(r.status_code, 200)
        data = r.get_json()
        self.assertTrue(data.get("success"))
        for key in ("expected_days_str", "similar_ipos", "factors", "disclaimer", "ceiling_strength"):
            self.assertIn(key, data)

    def test_predict_ipo_by_id(self):
        r = self._post_predict({"ipo_id": "SSAAT"})
        self.assertEqual(r.status_code, 200)
        data = r.get_json()
        self.assertTrue(data.get("success"))
        self.assertEqual(data["ipo_info"]["id"], "SSAAT")

    def test_predict_ipo_missing_params(self):
        r = self._post_predict({"size_mln": 1000})
        self.assertEqual(r.status_code, 400)
        data = r.get_json()
        # 400 eksik parametre yuzunden olmali (CSRF/oturum hatasi degil)
        self.assertNotEqual(data.get("code"), "CSRF_FAILED")
        self.assertIn("error", data)

    def test_predict_ipo_requires_login(self):
        anon = self.app.test_client()
        r = self._post_predict({"ipo_id": "SSAAT"}, headers=testing_db.csrf_headers(anon), client=anon)
        self.assertEqual(r.status_code, 401)

    def test_predict_ipo_requires_csrf(self):
        if not self.headers:
            self.skipTest("CSRF korumasi yok")
        r = self._post_predict({"ipo_id": "SSAAT"}, headers={})
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.get_json().get("code"), "CSRF_FAILED")


if __name__ == "__main__":
    unittest.main(verbosity=2)
