"""Dağıtım altyapısı testleri: /healthz, ProxyFix (TRUST_PROXY), güvenli çerez, loglama, wsgi."""
import logging
import os
import shutil
import sys
import tempfile
import unittest
from logging.handlers import RotatingFileHandler
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import testing_db  # noqa: F401  (proje importlarindan once: gercek DB'yi korur, agi kapatir)

from flask import Flask, jsonify, request, session  # noqa: E402
from werkzeug.middleware.proxy_fix import ProxyFix  # noqa: E402


class HealthzTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = testing_db.import_app()
        cls.app.config["TESTING"] = True

    def setUp(self):
        self.client = self.app.test_client()

    def test_healthz_ok(self):
        resp = self.client.get("/healthz")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json(), {"status": "ok", "db": "ok"})
        self.assertIn("no-store", resp.headers.get("Cache-Control", ""))

    def test_healthz_does_not_require_login(self):
        # Giriş yapılmamış istemci yönlendirilmemeli / 401 almamalı
        resp = self.client.get("/healthz", headers={"Accept": "application/json"})
        self.assertEqual(resp.status_code, 200)

    def test_healthz_reports_db_failure(self):
        import app as app_module

        missing = os.path.join(tempfile.gettempdir(), "mpt_yok_dizin_xyz", "yok.db")
        with patch.object(app_module, "DB_PATH", missing), \
                self.assertLogs("app", level="WARNING"):
            resp = self.client.get("/healthz")
        self.assertEqual(resp.status_code, 503)
        self.assertEqual(resp.get_json()["status"], "error")
        self.assertFalse(os.path.exists(missing), "saglik kontrolu DB dosyasi olusturmamali")

    def test_healthz_post_not_allowed(self):
        resp = self.client.post("/healthz")
        self.assertIn(resp.status_code, (400, 405))  # CSRF (400) veya method (405)


class DeploymentConfigTests(unittest.TestCase):
    def _fresh_app(self):
        app = Flask("deploy_test")
        app.secret_key = "test-secret"

        @app.route("/ip")
        def ip():
            return jsonify(remote_addr=request.remote_addr, scheme=request.scheme, host=request.host)

        @app.route("/set")
        def set_session():
            session["x"] = 1
            return "ok"

        return app

    def test_no_env_no_changes(self):
        from security import apply_deployment_config

        app = self._fresh_app()
        original = app.wsgi_app
        applied = apply_deployment_config(app, environ={})
        self.assertEqual(applied, {})
        self.assertEqual(app.wsgi_app, original)
        self.assertFalse(app.config.get("SESSION_COOKIE_SECURE"))

    def test_real_app_not_wrapped_without_trust_proxy(self):
        if os.environ.get("TRUST_PROXY"):
            self.skipTest("TRUST_PROXY ortamda ayarli")
        app = testing_db.import_app()
        self.assertNotIsInstance(app.wsgi_app, ProxyFix)

    def test_trust_proxy_applies_proxyfix(self):
        from security import apply_deployment_config

        app = self._fresh_app()
        applied = apply_deployment_config(app, environ={"TRUST_PROXY": "2"})
        self.assertEqual(applied.get("trust_proxy"), 2)
        self.assertIsInstance(app.wsgi_app, ProxyFix)
        self.assertEqual(app.wsgi_app.x_for, 2)
        self.assertEqual(app.wsgi_app.x_proto, 2)
        self.assertEqual(app.wsgi_app.x_host, 2)

        # İki kez çağrılırsa çift sarmalanmamalı
        apply_deployment_config(app, environ={"TRUST_PROXY": "2"})
        self.assertNotIsInstance(app.wsgi_app.app, ProxyFix)

        resp = app.test_client().get("/ip", headers={
            "X-Forwarded-For": "203.0.113.7, 10.0.0.2",
            "X-Forwarded-Proto": "https, http",
            "X-Forwarded-Host": "borsa.example.com, internal",
        })
        data = resp.get_json()
        self.assertEqual(data["remote_addr"], "203.0.113.7")
        self.assertEqual(data["scheme"], "https")
        self.assertEqual(data["host"], "borsa.example.com")

    def test_without_proxy_forwarded_header_ignored(self):
        from security import apply_deployment_config

        app = self._fresh_app()
        apply_deployment_config(app, environ={})
        data = app.test_client().get("/ip", headers={"X-Forwarded-For": "203.0.113.7"}).get_json()
        self.assertNotEqual(data["remote_addr"], "203.0.113.7")

    def test_invalid_trust_proxy_ignored(self):
        from security import apply_deployment_config

        app = self._fresh_app()
        with self.assertLogs("security", level="WARNING"):
            applied = apply_deployment_config(app, environ={"TRUST_PROXY": "abc"})
        self.assertNotIn("trust_proxy", applied)
        self.assertNotIsInstance(app.wsgi_app, ProxyFix)

    def test_session_cookie_secure(self):
        from security import apply_deployment_config

        app = self._fresh_app()
        applied = apply_deployment_config(app, environ={"SESSION_COOKIE_SECURE": "1"})
        self.assertTrue(applied.get("session_cookie_secure"))
        self.assertTrue(app.config["SESSION_COOKIE_SECURE"])
        self.assertTrue(app.config["REMEMBER_COOKIE_SECURE"])
        resp = app.test_client().get("/set", base_url="https://localhost")
        cookie = resp.headers.get("Set-Cookie", "")
        self.assertIn("Secure", cookie)

    def test_session_cookie_secure_off_values(self):
        from security import apply_deployment_config

        for value in ("0", "false", "", "no"):
            app = self._fresh_app()
            apply_deployment_config(app, environ={"SESSION_COOKIE_SECURE": value})
            self.assertFalse(app.config.get("SESSION_COOKIE_SECURE"), value)


class LoggingConfigTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="mpt_log_test_")
        root = logging.getLogger()
        self._saved_handlers = list(root.handlers)
        self._saved_level = root.level

    def tearDown(self):
        root = logging.getLogger()
        for handler in list(root.handlers):
            if handler not in self._saved_handlers:
                root.removeHandler(handler)
                handler.close()
        for handler in self._saved_handlers:
            if handler not in root.handlers:
                root.addHandler(handler)
        root.setLevel(self._saved_level)
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _our_handlers(self):
        import logging_config

        return [h for h in logging.getLogger().handlers if getattr(h, logging_config._MARKER, False)]

    def test_creates_rotating_file_handler(self):
        import logging_config

        env = {"LOG_MAX_BYTES": "2048", "LOG_BACKUP_COUNT": "3", "LOG_LEVEL": "DEBUG"}
        with patch.dict(os.environ, env):
            root = logging_config.configure_logging(log_dir=self.tmpdir, force=True)
        file_handlers = [h for h in self._our_handlers() if isinstance(h, RotatingFileHandler)]
        self.assertEqual(len(file_handlers), 1)
        fh = file_handlers[0]
        self.assertEqual(fh.maxBytes, 2048)
        self.assertEqual(fh.backupCount, 3)
        self.assertEqual(os.path.normcase(os.path.dirname(fh.baseFilename)), os.path.normcase(self.tmpdir))
        self.assertEqual(os.path.basename(fh.baseFilename), "app.log")
        self.assertEqual(root.level, logging.DEBUG)

        for h in self._our_handlers():
            if not isinstance(h, RotatingFileHandler):
                h.setLevel(logging.CRITICAL)
        logging.getLogger("test_infra").info("Türkçe karakter testi: ğüşöçıİ")
        fh.flush()
        with open(fh.baseFilename, encoding="utf-8") as f:
            content = f.read()
        self.assertIn("ğüşöçıİ", content)

    def test_rotation(self):
        import logging_config

        logging_config.configure_logging(log_dir=self.tmpdir, max_bytes=300, backup_count=2,
                                         level="INFO", force=True)
        for h in self._our_handlers():  # test çıktısını kirletmesin: konsolu sustur
            if not isinstance(h, RotatingFileHandler):
                h.setLevel(logging.CRITICAL)
        log = logging.getLogger("test_infra.rotation")
        for i in range(50):
            log.info("satir %03d %s", i, "x" * 40)
        names = sorted(os.listdir(self.tmpdir))
        self.assertIn("app.log", names)
        self.assertIn("app.log.1", names)
        self.assertIn("app.log.2", names)
        self.assertNotIn("app.log.3", names)

    def test_idempotent_and_force(self):
        import logging_config

        logging_config.configure_logging(log_dir=self.tmpdir, force=True)
        count = len(self._our_handlers())
        logging_config.configure_logging(log_dir=self.tmpdir)  # force=False: değişmez
        self.assertEqual(len(self._our_handlers()), count)
        logging_config.configure_logging(log_dir=self.tmpdir, force=True)
        self.assertEqual(len(self._our_handlers()), count)

    def test_log_to_file_disabled(self):
        import logging_config

        with patch.dict(os.environ, {"LOG_TO_FILE": "0"}):
            os.environ.pop("LOG_DIR", None)
            logging_config.configure_logging(force=True)
        self.assertFalse(any(isinstance(h, RotatingFileHandler) for h in self._our_handlers()))
        self.assertTrue(self._our_handlers(), "konsol handler'i olmali")

    def test_test_run_does_not_write_project_log_by_default(self):
        import logging_config

        with patch.dict(os.environ, {}):
            os.environ.pop("LOG_DIR", None)
            os.environ.pop("LOG_TO_FILE", None)
            logging_config.configure_logging(force=True)
        self.assertFalse(any(isinstance(h, RotatingFileHandler) for h in self._our_handlers()))

    def test_unwritable_dir_falls_back_to_console(self):
        import logging_config

        blocker = os.path.join(self.tmpdir, "dosya")
        with open(blocker, "w") as f:
            f.write("x")
        # Dosyanın altında klasör oluşturulamaz -> OSError -> yalnızca konsol
        with self.assertLogs("logging_config", level="WARNING"):
            logging_config.configure_logging(log_dir=os.path.join(blocker, "logs"), force=True)
        self.assertFalse(any(isinstance(h, RotatingFileHandler) for h in self._our_handlers()))

    def test_level_parsing(self):
        import logging_config

        self.assertEqual(logging_config._parse_level("warning"), logging.WARNING)
        self.assertEqual(logging_config._parse_level("bogus"), logging.INFO)
        self.assertEqual(logging_config._parse_level(logging.ERROR), logging.ERROR)


class WsgiTests(unittest.TestCase):
    def test_wsgi_exposes_app(self):
        app = testing_db.import_app()
        import wsgi

        self.assertIs(wsgi.app, app)
        self.assertIs(wsgi.application, app)

    def test_server_options(self):
        testing_db.import_app()
        import wsgi

        opts = wsgi.server_options({})
        self.assertEqual(opts["host"], "127.0.0.1")
        self.assertEqual(opts["port"], 8000)
        self.assertEqual(opts["threads"], 8)
        self.assertTrue(opts["clear_untrusted_proxy_headers"])

        opts = wsgi.server_options({"HOST": "0.0.0.0", "PORT": "9001", "WAITRESS_THREADS": "4",
                                    "TRUST_PROXY": "1"})
        self.assertEqual((opts["host"], opts["port"], opts["threads"]), ("0.0.0.0", 9001, 4))
        # Proxy arkasında X-Forwarded-* başlıkları ProxyFix'e ulaşmalı
        self.assertFalse(opts["clear_untrusted_proxy_headers"])

        with self.assertLogs("wsgi", level="WARNING"):
            opts = wsgi.server_options({"PORT": "abc", "WAITRESS_THREADS": "0"})
        self.assertEqual(opts["port"], 8000)
        self.assertEqual(opts["threads"], 1)

    def test_waitress_importable(self):
        try:
            import waitress  # noqa: F401
        except ImportError:
            self.fail("waitress kurulu degil (requirements.txt)")


if __name__ == "__main__":
    unittest.main()
