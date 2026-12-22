"""Hesap yönetimi testleri: şifre sıfırlama, e-posta doğrulama, hesabım, çıkış, kayıt onayı."""
import os
import re
import sqlite3
import sys
import unittest
import uuid
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import testing_db  # noqa: F401  (proje importlarindan once: gercek DB'yi korur, agi kapatir)

PASSWORD = "eski-parola-123"
NEW_PASSWORD = "yeni-parola-456"


def _unique_email(prefix="hesap"):
    return f"{prefix}-{uuid.uuid4().hex[:10]}@example.com"


class AccountTestBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = testing_db.import_app()
        cls.app.config["TESTING"] = True

    def setUp(self):
        from routes import account
        import security

        self.account = account
        account.reset_rate_limits()
        security.login_limiter.clear()
        security.login_ip_limiter.clear()
        security.register_limiter.clear()

        # SMTP yapılandırması test ortamına sızmasın; gönderilen e-postaları yakala
        self._env = patch.dict(os.environ, {}, clear=False)
        self._env.start()
        for key in ("SMTP_HOST", "REQUIRE_EMAIL_VERIFICATION", "APP_BASE_URL"):
            os.environ.pop(key, None)
        self.sent = []
        self._mail = patch("services.mailer.send_email", side_effect=self._capture_mail)
        self._mail.start()

        self.client = self.app.test_client()

    def tearDown(self):
        self._mail.stop()
        self._env.stop()

    def _capture_mail(self, to, subject, body_text, body_html=None):
        self.sent.append({"to": to, "subject": subject, "body": body_text})
        return True

    # --- yardımcılar ---------------------------------------------------

    def create_user(self, email=None, password=PASSWORD, verified=True):
        from auth import User

        user = User.create(email or _unique_email(), password, email_verified=verified)
        self.assertIsNotNone(user)
        return user

    def login(self, user):
        with self.client.session_transaction() as sess:
            sess["_user_id"] = user.get_id()
            sess["_fresh"] = True

    def csrf(self):
        return testing_db.csrf_headers(self.client)["X-CSRFToken"]

    def post(self, url, data=None, **kwargs):
        data = dict(data or {})
        data.setdefault("csrf_token", self.csrf())
        return self.client.post(url, data=data, **kwargs)

    def is_logged_in(self):
        with self.client.session_transaction() as sess:
            return "_user_id" in sess

    def extract_link(self, path_prefix):
        self.assertTrue(self.sent, "E-posta gonderilmedi")
        m = re.search(r"https?://\S*?(" + re.escape(path_prefix) + r"[^\s]+)", self.sent[-1]["body"])
        self.assertIsNotNone(m, self.sent[-1]["body"])
        return m.group(1)

    @staticmethod
    def db_row(sql, params=()):
        from config import DB_PATH

        conn = sqlite3.connect(DB_PATH)
        try:
            return conn.execute(sql, params).fetchone()
        finally:
            conn.close()


class TestSchema(AccountTestBase):
    def test_columns_exist_and_setup_idempotent(self):
        import auth
        from config import DB_PATH

        auth.setup_users_table()  # ikinci kez çalışması sorun olmamalı
        conn = sqlite3.connect(DB_PATH)
        try:
            cols = {r[1]: r for r in conn.execute("PRAGMA table_info(users)")}
        finally:
            conn.close()
        self.assertIn("email_verified", cols)
        self.assertIn("terms_accepted_at", cols)
        # Mevcut (migrasyon öncesi) kullanıcılar kilitlenmesin: DEFAULT 1
        self.assertEqual(str(cols["email_verified"][4]), "1")

    def test_new_user_defaults_unverified(self):
        user = self.create_user(verified=False)
        self.assertFalse(user.email_verified)
        row = self.db_row("SELECT email_verified FROM users WHERE id=?", (user.id,))
        self.assertEqual(row[0], 0)


class TestMailer(unittest.TestCase):
    def test_dev_mode_logs_and_returns_false(self):
        from services import mailer

        # Varsayilan: govde (baglanti) loga yazilmaz, yalnizca alici/konu
        with patch.dict(os.environ, {}, clear=False):
            for key in ("SMTP_HOST", "FLASK_DEBUG", "MAIL_LOG_BODY"):
                os.environ.pop(key, None)
            with self.assertLogs("services.mailer", level="WARNING") as logs:
                ok = mailer.send_email("a@example.com", "Konu", "Bağlantı: http://x/y")
        self.assertFalse(ok)
        out = "\n".join(logs.output)
        self.assertIn("a@example.com", out)
        self.assertNotIn("http://x/y", out)

        # MAIL_LOG_BODY=1 (gelistirme): baglanti loga yazilir
        with patch.dict(os.environ, {"MAIL_LOG_BODY": "1"}, clear=False):
            os.environ.pop("SMTP_HOST", None)
            with self.assertLogs("services.mailer", level="WARNING") as logs:
                ok = mailer.send_email("a@example.com", "Konu", "Bağlantı: http://x/y")
        self.assertFalse(ok)
        self.assertIn("http://x/y", "\n".join(logs.output))

    def test_smtp_mode_sends(self):
        from services import mailer

        with patch.dict(os.environ, {"SMTP_HOST": "smtp.example.com", "SMTP_PORT": "587",
                                     "SMTP_USER": "u", "SMTP_PASSWORD": "p",
                                     "SMTP_FROM": "no-reply@example.com", "SMTP_USE_TLS": "1"}):
            with patch("services.mailer.smtplib.SMTP") as smtp_cls:
                ok = mailer.send_email("a@example.com", "Konu", "Gövde")
        self.assertTrue(ok)
        server = smtp_cls.return_value
        server.starttls.assert_called_once()
        server.login.assert_called_once_with("u", "p")
        server.send_message.assert_called_once()

    def test_smtp_failure_returns_false(self):
        import smtplib
        from services import mailer

        with patch.dict(os.environ, {"SMTP_HOST": "smtp.example.com"}):
            with patch("services.mailer.smtplib.SMTP", side_effect=smtplib.SMTPConnectError(421, "x")):
                self.assertFalse(mailer.send_email("a@example.com", "Konu", "Gövde"))


class TestPasswordReset(AccountTestBase):
    def test_login_page_has_forgot_link(self):
        r = self.client.get("/login")
        self.assertIn("/sifremi-unuttum", r.get_data(as_text=True))

    def test_full_reset_flow(self):
        user = self.create_user()
        r = self.post("/sifremi-unuttum", {"email": user.email.upper()})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.sent[0]["to"], user.email)
        link = self.extract_link("/sifre-sifirla/")

        r = self.client.get(link)
        self.assertEqual(r.status_code, 200)
        self.assertIn('name="password"', r.get_data(as_text=True))

        # Kısa şifre ve eşleşmeyen şifre reddedilir
        r = self.post(link, {"password": "kisa", "password_confirm": "kisa"})
        self.assertEqual(r.status_code, 400)
        r = self.post(link, {"password": NEW_PASSWORD, "password_confirm": NEW_PASSWORD + "x"})
        self.assertEqual(r.status_code, 400)

        r = self.post(link, {"password": NEW_PASSWORD, "password_confirm": NEW_PASSWORD})
        self.assertEqual(r.status_code, 302)
        self.assertIn("/login", r.headers["Location"])

        from auth import User
        updated = User.get_by_id(user.id)
        self.assertTrue(updated.check_password(NEW_PASSWORD))
        self.assertFalse(updated.check_password(PASSWORD))

        # Yeni şifreyle giriş
        r = self.post("/login", {"email": user.email, "password": NEW_PASSWORD})
        self.assertEqual(r.status_code, 302)
        self.assertTrue(self.is_logged_in())

    def test_token_reuse_after_password_change_is_invalid(self):
        user = self.create_user()
        self.post("/sifremi-unuttum", {"email": user.email})
        link = self.extract_link("/sifre-sifirla/")
        r = self.post(link, {"password": NEW_PASSWORD, "password_confirm": NEW_PASSWORD})
        self.assertEqual(r.status_code, 302)

        # Aynı bağlantı ikinci kez kullanılamaz
        r = self.client.get(link)
        self.assertEqual(r.status_code, 400)
        r = self.post(link, {"password": "baska-parola-789", "password_confirm": "baska-parola-789"})
        self.assertEqual(r.status_code, 400)
        from auth import User
        self.assertTrue(User.get_by_id(user.id).check_password(NEW_PASSWORD))

    def test_token_invalid_after_password_changed_elsewhere(self):
        from auth import User

        user = self.create_user()
        with self.app.test_request_context():
            token = self.account.make_reset_token(user)
        User.get_by_id(user.id).set_password(NEW_PASSWORD)
        r = self.client.get(f"/sifre-sifirla/{token}")
        self.assertEqual(r.status_code, 400)

    def test_expired_token(self):
        user = self.create_user()
        with self.app.test_request_context():
            token = self.account.make_reset_token(user)
            self.assertIsNotNone(self.account.load_reset_token(token))
            self.assertIsNone(self.account.load_reset_token(token, max_age=-1))
        # Süre dolumunu route üzerinden de doğrula (max_age varsayılanı tanımda bağlandığı için sarılır)
        orig = self.account.load_reset_token
        with patch.object(self.account, "load_reset_token", lambda t: orig(t, max_age=-1)):
            r = self.client.get(f"/sifre-sifirla/{token}")
        self.assertEqual(r.status_code, 400)
        self.assertIn("süresi dolmuş", r.get_data(as_text=True))

    def test_tampered_token(self):
        r = self.client.get("/sifre-sifirla/bozuk.token.degeri")
        self.assertEqual(r.status_code, 400)

    def test_unknown_email_same_response(self):
        user = self.create_user()
        r_known = self.post("/sifremi-unuttum", {"email": user.email})
        r_unknown = self.post("/sifremi-unuttum", {"email": _unique_email("yok")})
        self.assertEqual(r_known.status_code, r_unknown.status_code)
        self.assertEqual(r_known.get_data(as_text=True), r_unknown.get_data(as_text=True))
        self.assertEqual(len(self.sent), 1)  # sadece kayıtlı adrese gönderildi

    def test_invalid_email_rejected(self):
        r = self.post("/sifremi-unuttum", {"email": "gecersiz"})
        self.assertEqual(r.status_code, 400)
        self.assertEqual(self.sent, [])

    def test_rate_limit_per_email_silent(self):
        user = self.create_user()
        bodies = set()
        for _ in range(5):
            r = self.post("/sifremi-unuttum", {"email": user.email})
            self.assertEqual(r.status_code, 200)
            bodies.add(r.get_data(as_text=True))
        self.assertEqual(len(bodies), 1)  # yanıt değişmez
        self.assertEqual(len(self.sent), self.account.reset_request_email_limiter.limit)

    def test_rate_limit_per_ip(self):
        limit = self.account.reset_request_ip_limiter.limit
        for _ in range(limit):
            r = self.post("/sifremi-unuttum", {"email": _unique_email("ip")})
            self.assertEqual(r.status_code, 200)
        r = self.post("/sifremi-unuttum", {"email": _unique_email("ip")})
        self.assertEqual(r.status_code, 429)

    def test_reset_requires_csrf(self):
        r = self.client.post("/sifremi-unuttum", data={"email": "a@example.com"})
        self.assertEqual(r.status_code, 400)
        self.assertEqual(self.sent, [])

    def test_reset_marks_email_verified(self):
        from auth import User

        user = self.create_user(verified=False)
        self.post("/sifremi-unuttum", {"email": user.email})
        link = self.extract_link("/sifre-sifirla/")
        self.post(link, {"password": NEW_PASSWORD, "password_confirm": NEW_PASSWORD})
        self.assertTrue(User.get_by_id(user.id).email_verified)


class TestEmailVerification(AccountTestBase):
    def register(self, email, accept=True, password=PASSWORD):
        data = {"email": email, "password": password, "password_confirm": password}
        if accept:
            data["terms_accept"] = "1"
        return self.post("/register", data)

    def test_register_sends_verification_and_soft_mode_login(self):
        from auth import User

        email = _unique_email("kayit")
        r = self.register(email)
        self.assertEqual(r.status_code, 302)
        self.assertTrue(self.is_logged_in())  # yumuşak mod: giriş yapılmış
        user = User.get_by_email(email)
        self.assertFalse(user.email_verified)
        self.assertEqual(self.sent[-1]["to"], email)

        # Uyarı bandı görünür
        page = self.client.get("/").get_data(as_text=True)
        self.assertIn("email-verify-banner", page)

        link = self.extract_link("/verify-email/")
        r = self.client.get(link)
        self.assertEqual(r.status_code, 200)
        self.assertTrue(User.get_by_email(email).email_verified)
        page = self.client.get("/").get_data(as_text=True)
        self.assertNotIn("email-verify-banner", page)

        # Tekrar tıklamak sorun değil
        self.assertEqual(self.client.get(link).status_code, 200)

    def test_invalid_verification_token(self):
        r = self.client.get("/verify-email/gecersiz-token")
        self.assertEqual(r.status_code, 400)

    def test_verification_token_expired(self):
        user = self.create_user(verified=False)
        with self.app.test_request_context():
            token = self.account.make_verify_token(user)
            self.assertIsNone(self.account.load_verify_token(token, max_age=-1))
            self.assertEqual(self.account.load_verify_token(token).id, user.id)

    def test_require_mode_blocks_unverified_login(self):
        from auth import User

        os.environ["REQUIRE_EMAIL_VERIFICATION"] = "1"
        email = _unique_email("zorunlu")
        r = self.register(email)
        self.assertEqual(r.status_code, 302)
        self.assertIn("/login", r.headers["Location"])
        self.assertFalse(self.is_logged_in())

        r = self.post("/login", {"email": email, "password": PASSWORD})
        self.assertEqual(r.status_code, 403)
        self.assertFalse(self.is_logged_in())
        self.assertIn("doğrula", r.get_data(as_text=True))

        # Yanlış şifrede doğrulama durumu ifşa edilmez
        r = self.post("/login", {"email": email, "password": "yanlis-parola"})
        self.assertEqual(r.status_code, 200)
        self.assertIn("hatalı", r.get_data(as_text=True))

        # Giriş yapmadan yeniden gönderme (genel yanıt)
        n = len(self.sent)
        r = self.post("/verify-email/resend", {"email": email})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(len(self.sent), n + 1)
        r2 = self.post("/verify-email/resend", {"email": _unique_email("yok")})
        self.assertEqual(r2.get_data(as_text=True), r.get_data(as_text=True))
        self.assertEqual(len(self.sent), n + 1)

        link = self.extract_link("/verify-email/")
        self.client.get(link)
        self.assertTrue(User.get_by_email(email).email_verified)
        r = self.post("/login", {"email": email, "password": PASSWORD})
        self.assertEqual(r.status_code, 302)
        self.assertTrue(self.is_logged_in())

    def test_require_mode_existing_verified_users_unaffected(self):
        os.environ["REQUIRE_EMAIL_VERIFICATION"] = "1"
        user = self.create_user(verified=True)
        r = self.post("/login", {"email": user.email, "password": PASSWORD})
        self.assertEqual(r.status_code, 302)

    def test_resend_from_account_rate_limited(self):
        user = self.create_user(verified=False)
        self.login(user)
        limit = self.account.verification_resend_limiter.limit
        for _ in range(limit):
            r = self.post("/verify-email/resend")
            self.assertEqual(r.status_code, 302)
        self.assertEqual(len(self.sent), limit)
        r = self.post("/verify-email/resend", follow_redirects=True)
        self.assertEqual(len(self.sent), limit)
        self.assertIn("Çok fazla", r.get_data(as_text=True))

    def test_resend_when_already_verified(self):
        user = self.create_user(verified=True)
        self.login(user)
        r = self.post("/verify-email/resend", follow_redirects=True)
        self.assertEqual(self.sent, [])
        self.assertIn("zaten doğrulanmış", r.get_data(as_text=True))


class TestRegisterConsent(AccountTestBase):
    def test_consent_required(self):
        from auth import User

        email = _unique_email("onaysiz")
        r = self.post("/register", {"email": email, "password": PASSWORD, "password_confirm": PASSWORD})
        self.assertEqual(r.status_code, 200)
        self.assertIn("kabul etmelisiniz", r.get_data(as_text=True))
        self.assertIsNone(User.get_by_email(email))
        self.assertEqual(self.sent, [])

    def test_consent_timestamp_stored(self):
        from auth import User

        email = _unique_email("onayli")
        r = self.post("/register", {"email": email, "password": PASSWORD, "password_confirm": PASSWORD,
                                    "terms_accept": "1"})
        self.assertEqual(r.status_code, 302)
        user = User.get_by_email(email)
        self.assertIsNotNone(user.terms_accepted_at)
        self.assertRegex(user.terms_accepted_at, r"^\d{4}-\d{2}-\d{2}T")

    def test_register_page_links_legal_pages(self):
        html = self.client.get("/register").get_data(as_text=True)
        self.assertIn('name="terms_accept"', html)
        self.assertIn("/kvkk", html)
        self.assertIn("/kullanim-kosullari", html)


class TestAccountPage(AccountTestBase):
    def test_requires_login(self):
        r = self.client.get("/hesap")
        self.assertEqual(r.status_code, 302)
        self.assertIn("/login", r.headers["Location"])

    def test_shows_email_and_membership(self):
        user = self.create_user()
        self.login(user)
        r = self.client.get("/hesap")
        self.assertEqual(r.status_code, 200)
        html = r.get_data(as_text=True)
        self.assertIn(user.email, html)
        self.assertIn("Ücretsiz", html)

    def test_shows_premium_until_when_column_exists(self):
        from config import DB_PATH

        user = self.create_user()
        conn = sqlite3.connect(DB_PATH)
        try:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(users)")}
            if "premium_until" not in cols:
                self.skipTest("users.premium_until kolonu henüz yok")
            conn.execute("UPDATE users SET is_premium=1, premium_until=? WHERE id=?",
                         ("2030-05-17T00:00:00", user.id))
            conn.commit()
        finally:
            conn.close()
        self.login(user)
        html = self.client.get("/hesap").get_data(as_text=True)
        self.assertIn("Premium", html)
        self.assertIn("17.05.2030", html)

    def test_change_password(self):
        from auth import User

        user = self.create_user()
        self.login(user)
        # Yanlış mevcut şifre
        r = self.post("/hesap/sifre", {"current_password": "yanlis-parola",
                                      "new_password": NEW_PASSWORD, "new_password_confirm": NEW_PASSWORD},
                      follow_redirects=True)
        self.assertIn("Mevcut şifreniz hatalı", r.get_data(as_text=True))
        self.assertTrue(User.get_by_id(user.id).check_password(PASSWORD))
        # Eşleşmeyen yeni şifre
        r = self.post("/hesap/sifre", {"current_password": PASSWORD,
                                      "new_password": NEW_PASSWORD, "new_password_confirm": "farkli-parola"},
                      follow_redirects=True)
        self.assertIn("eşleşmiyor", r.get_data(as_text=True))
        # Kısa yeni şifre
        r = self.post("/hesap/sifre", {"current_password": PASSWORD,
                                      "new_password": "kisa", "new_password_confirm": "kisa"},
                      follow_redirects=True)
        self.assertIn("en az 8", r.get_data(as_text=True))
        self.assertTrue(User.get_by_id(user.id).check_password(PASSWORD))
        # Başarılı
        r = self.post("/hesap/sifre", {"current_password": PASSWORD,
                                      "new_password": NEW_PASSWORD, "new_password_confirm": NEW_PASSWORD},
                      follow_redirects=True)
        self.assertIn("başarıyla değiştirildi", r.get_data(as_text=True))
        updated = User.get_by_id(user.id)
        self.assertTrue(updated.check_password(NEW_PASSWORD))
        self.assertFalse(updated.check_password(PASSWORD))

    def test_password_change_logs_out_other_sessions(self):
        user = self.create_user()
        self.login(user)
        other = self.app.test_client()          # ikinci cihaz
        with other.session_transaction() as sess:
            sess["_user_id"] = user.get_id()
            sess["_fresh"] = True
        self.assertEqual(other.get("/hesap").status_code, 200)

        r = self.post("/hesap/sifre", {"current_password": PASSWORD,
                                      "new_password": NEW_PASSWORD, "new_password_confirm": NEW_PASSWORD})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(self.client.get("/hesap").status_code, 200)   # bu oturum yenilendi
        self.assertEqual(other.get("/hesap").status_code, 302)         # diger oturum dustu

    def test_session_id_requires_valid_fingerprint(self):
        from auth import User

        user = self.create_user()
        self.assertEqual(User.get_by_session_id(user.get_id()).id, user.id)
        self.assertIsNone(User.get_by_session_id(str(user.id)))            # eski bicim
        self.assertIsNone(User.get_by_session_id(f"{user.id}:sahte"))
        self.assertIsNone(User.get_by_session_id("abc:def"))
        user.set_password(NEW_PASSWORD)
        self.assertNotEqual(User.get_by_id(user.id).get_id(), None)

    def test_change_password_rate_limited(self):
        from auth import User

        user = self.create_user()
        self.login(user)
        limit = self.account.account_password_limiter.limit
        for _ in range(limit):
            self.post("/hesap/sifre", {"current_password": "yanlis-parola",
                                      "new_password": NEW_PASSWORD, "new_password_confirm": NEW_PASSWORD})
        r = self.post("/hesap/sifre", {"current_password": PASSWORD,
                                      "new_password": NEW_PASSWORD, "new_password_confirm": NEW_PASSWORD},
                      follow_redirects=True)
        self.assertIn("Çok fazla", r.get_data(as_text=True))
        self.assertTrue(User.get_by_id(user.id).check_password(PASSWORD))

    def test_change_password_requires_csrf(self):
        user = self.create_user()
        self.login(user)
        r = self.client.post("/hesap/sifre", data={"current_password": PASSWORD, "new_password": NEW_PASSWORD,
                                                  "new_password_confirm": NEW_PASSWORD})
        self.assertEqual(r.status_code, 400)

    def test_delete_account_cascade(self):
        import auth
        from auth import User

        user = self.create_user()
        other = self.create_user()
        auth.save_portfolio(user.id, "Benim", {"AKBNK.IS": 1.0})
        auth.save_portfolio(other.id, "Diger", {"GARAN.IS": 1.0})
        from config import DB_PATH
        conn = sqlite3.connect(DB_PATH)
        try:
            for uid in (user.id, other.id):
                conn.execute(
                    "INSERT INTO leaderboard (user_id, week_start_date, week_end_date, user_return, ai_return, is_winner)"
                    " VALUES (?, '2026-01-05', '2026-01-09', 0.01, 0.02, 0)", (uid,))
            conn.commit()
        finally:
            conn.close()

        self.login(user)
        # Yanlış şifre -> silinmez
        r = self.post("/hesap/sil", {"password": "yanlis-parola", "confirm_delete": "1"}, follow_redirects=True)
        self.assertIn("hatalı", r.get_data(as_text=True))
        self.assertIsNotNone(User.get_by_id(user.id))
        # Onay kutusu yok -> silinmez
        r = self.post("/hesap/sil", {"password": PASSWORD}, follow_redirects=True)
        self.assertIsNotNone(User.get_by_id(user.id))

        r = self.post("/hesap/sil", {"password": PASSWORD, "confirm_delete": "1"})
        self.assertEqual(r.status_code, 200)
        self.assertIn("silindi", r.get_data(as_text=True))
        self.assertIsNone(User.get_by_id(user.id))
        self.assertFalse(self.is_logged_in())
        self.assertEqual(self.db_row("SELECT COUNT(*) FROM user_portfolios WHERE user_id=?", (user.id,))[0], 0)
        self.assertEqual(self.db_row("SELECT COUNT(*) FROM leaderboard WHERE user_id=?", (user.id,))[0], 0)
        # Diğer kullanıcının verileri yerinde
        self.assertIsNotNone(User.get_by_id(other.id))
        self.assertEqual(self.db_row("SELECT COUNT(*) FROM user_portfolios WHERE user_id=?", (other.id,))[0], 1)
        self.assertEqual(self.db_row("SELECT COUNT(*) FROM leaderboard WHERE user_id=?", (other.id,))[0], 1)
        # Hesap sayfası artık giriş istiyor
        self.assertEqual(self.client.get("/hesap").status_code, 302)


class TestLogout(AccountTestBase):
    def test_get_does_not_log_out(self):
        user = self.create_user()
        self.login(user)
        r = self.client.get("/logout")
        self.assertEqual(r.status_code, 200)
        self.assertIn('method="POST"', r.get_data(as_text=True))
        self.assertTrue(self.is_logged_in())

    def test_get_when_anonymous_redirects_home(self):
        r = self.client.get("/logout")
        self.assertEqual(r.status_code, 302)

    def test_post_without_csrf_rejected(self):
        user = self.create_user()
        self.login(user)
        r = self.client.post("/logout")
        self.assertEqual(r.status_code, 400)
        self.assertTrue(self.is_logged_in())

    def test_post_with_csrf_logs_out(self):
        user = self.create_user()
        self.login(user)
        r = self.post("/logout")
        self.assertEqual(r.status_code, 302)
        self.assertFalse(self.is_logged_in())

    def test_templates_use_post_logout_forms(self):
        user = self.create_user()
        self.login(user)
        html = self.client.get("/").get_data(as_text=True)
        self.assertNotIn('href="/logout"', html)
        self.assertIn('action="/logout"', html)
        self.assertIn('href="/hesap"', html)


if __name__ == "__main__":
    unittest.main()
