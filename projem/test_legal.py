"""Yasal sayfalar (KVKK, kullanım koşulları, risk bildirimi), yasal alt bilgi ve abonelik sayfası testleri."""
import os
import sys
import unittest
import uuid
from datetime import datetime
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import testing_db  # noqa: F401  (proje importlarindan once: gercek DB'yi korur, agi kapatir)

LEGAL_PAGES = {
    "/kvkk": ["Aydınlatma Metni", "Veri Sorumlusu", "E-posta", "şifre", "IP adresi",
              "Hukuki Sebepler", "Saklama Süresi", "Madde 11"],
    "/kullanim-kosullari": ["Kullanım Koşulları", "yatırım danışmanlığı", "Premium"],
    "/risk-bildirimi": ["Yatırım Tavsiyesi Değildir", "Sermaye Piyasası", "Model Tahminleri Garanti Değildir",
                        "Geçmiş Performans"],
}


class TestLegalPages(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = testing_db.import_app()

    def setUp(self):
        self.client = self.app.test_client()

    def test_pages_render_logged_out(self):
        for path, phrases in LEGAL_PAGES.items():
            r = self.client.get(path)
            self.assertEqual(r.status_code, 200, path)
            html = r.get_data(as_text=True)
            for phrase in phrases:
                self.assertIn(phrase, html, f"{path}: '{phrase}' yok")
            # hukukçu incelemesi uyarısı görünür olmalı
            self.assertIn("hukukçu", html, path)
            self.assertIn("template-note", html, path)
            self.assertIn('class="legal-footer"', html, path)

    def test_pages_render_logged_in(self):
        testing_db.login_test_user(self.client, email=f"legal-{uuid.uuid4().hex[:10]}@example.com")
        for path in LEGAL_PAGES:
            self.assertEqual(self.client.get(path).status_code, 200, path)

    def test_kvkk_placeholders_and_env(self):
        with patch.dict(os.environ, {"DATA_CONTROLLER_NAME": "", "CONTACT_EMAIL": ""}):
            html = self.client.get("/kvkk").get_data(as_text=True)
        self.assertIn("DATA_CONTROLLER_NAME", html)  # yer tutucu
        self.assertIn("destek@portfoyoptim.com", html)
        with patch.dict(os.environ, {"DATA_CONTROLLER_NAME": "Örnek Teknoloji A.Ş.",
                                     "CONTACT_EMAIL": "kvkk@example.com"}):
            html = self.client.get("/kvkk").get_data(as_text=True)
        self.assertIn("Örnek Teknoloji A.Ş.", html)
        self.assertIn("mailto:kvkk@example.com", html)
        self.assertNotIn("DATA_CONTROLLER_NAME ile", html)

    def test_env_values_are_escaped(self):
        with patch.dict(os.environ, {"DATA_CONTROLLER_NAME": "<script>alert(1)</script>"}):
            html = self.client.get("/kvkk").get_data(as_text=True)
        self.assertNotIn("<script>alert(1)</script>", html)

    def test_footer_content(self):
        html = self.client.get("/risk-bildirimi").get_data(as_text=True)
        self.assertIn("Yatırım tavsiyesi değildir", html)
        for link in ('href="/kvkk"', 'href="/kullanim-kosullari"', 'href="/risk-bildirimi"'):
            self.assertIn(link, html)
        self.assertIn(f"&copy; {datetime.now().year}", html)

    def test_footer_renders_standalone(self):
        from flask import render_template_string
        with self.app.test_request_context("/"):
            html = render_template_string("{% include '_legal_footer.html' %}")
        self.assertIn("Yatırım tavsiyesi değildir", html)
        self.assertIn(str(datetime.now().year), html)
        # context processor olmasa da hata vermemeli
        from jinja2 import Environment, FileSystemLoader
        env = Environment(loader=FileSystemLoader(os.path.join(os.path.dirname(os.path.abspath(__file__)), "templates")))
        self.assertIn("Risk Bildirimi", env.get_template("_legal_footer.html").render())


class TestAbonelikPage(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = testing_db.import_app()
        import subscriptions
        cls.subs = subscriptions

    def setUp(self):
        self.client = self.app.test_client()

    def test_logged_out(self):
        with patch.dict(os.environ, {"CONTACT_EMAIL": "premium@example.com"}):
            r = self.client.get("/abonelik")
        self.assertEqual(r.status_code, 200)
        html = r.get_data(as_text=True)
        self.assertIn("yakında", html.lower())
        self.assertIn("mailto:premium@example.com?subject=", html)
        self.assertIn('class="legal-footer"', html)
        self.assertIn("/register", html)
        self.assertNotIn("Stripe", html)

    def test_odeme_keeps_working_with_plan(self):
        r = self.client.get("/odeme?plan=yearly")
        self.assertEqual(r.status_code, 200)
        html = r.get_data(as_text=True)
        self.assertIn("Premium Yıllık</strong> planını seçtiniz", html)
        r = self.client.get("/odeme?plan=<script>x</script>")
        self.assertEqual(r.status_code, 200)
        self.assertNotIn("<script>x</script>", r.get_data(as_text=True))

    def test_status_for_free_premium_and_admin_users(self):
        email = f"abonelik-{uuid.uuid4().hex[:10]}@example.com"
        user = testing_db.login_test_user(self.client, email=email)
        html = self.client.get("/abonelik").get_data(as_text=True)
        self.assertIn("Ücretsiz plan", html)
        self.assertIn(email, html)

        self.subs.grant_premium(user.id, until="2099-05-20")
        html = self.client.get("/abonelik").get_data(as_text=True)
        self.assertIn("Premium üyeliğiniz aktif", html)
        self.assertIn("20.05.2099", html)

        self.subs.grant_premium(user.id)
        html = self.client.get("/abonelik").get_data(as_text=True)
        self.assertIn("Süresiz Premium", html)

        self.subs.revoke_premium(user.id)
        self.subs.set_admin(user.id, True)
        html = self.client.get("/abonelik").get_data(as_text=True)
        self.assertIn("Yönetici hesabı", html)
        self.subs.set_admin(user.id, False)


if __name__ == "__main__":
    unittest.main()
