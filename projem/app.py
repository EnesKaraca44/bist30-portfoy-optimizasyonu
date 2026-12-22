import logging
import sqlite3
from pathlib import Path

from flask import Flask, request, jsonify, redirect, url_for, flash
from flask_login import LoginManager

from config import DB_PATH, SECRET_KEY, FLASK_DEBUG
from logging_config import configure_logging

# Konsol + logs/app.log (dönen dosya, UTF-8). Ayarlar: LOG_LEVEL, LOG_DIR, LOG_MAX_BYTES, LOG_BACKUP_COUNT
configure_logging()
logger = logging.getLogger(__name__)

# --- 1. Flask Uygulaması, DB ve BIST 30 Listesi ---
app = Flask(__name__)
app.secret_key = SECRET_KEY
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE='Lax',
    REMEMBER_COOKIE_HTTPONLY=True,
    REMEMBER_COOKIE_SAMESITE='Lax',
)

# CSRF koruması + Jinja csrf_token() yardımcısı
from security import init_security, wants_json_response, apply_deployment_config
init_security(app)
# Reverse proxy (TRUST_PROXY=n -> ProxyFix) ve HTTPS çerezleri (SESSION_COOKIE_SECURE=1)
apply_deployment_config(app)


def _db_ping():
    """Veritabanı erişilebilir mi? (salt-okunur bağlantı; dosya yoksa oluşturmaz)"""
    try:
        conn = sqlite3.connect(Path(DB_PATH).resolve().as_uri() + "?mode=ro", uri=True, timeout=2)
        try:
            conn.execute("SELECT count(*) FROM sqlite_master").fetchone()
        finally:
            conn.close()
        return True
    except sqlite3.Error as exc:
        logger.warning("Saglik kontrolu: veritabanina erisilemedi: %s", exc)
        return False


@app.route('/healthz', methods=['GET'])
def healthz():
    """Hafif sağlık kontrolü (Docker HEALTHCHECK, yük dengeleyici, izleme)."""
    if _db_ping():
        return jsonify({"status": "ok", "db": "ok"}), 200, {"Cache-Control": "no-store"}
    return jsonify({"status": "error", "db": "unavailable"}), 503, {"Cache-Control": "no-store"}


@app.errorhandler(500)
def internal_error(error):
    logger.exception("Sunucu hatasi: %s", error)
    if wants_json_response():
        return jsonify({"error": "Sunucu hatasi. Lütfen daha sonra tekrar deneyin."}), 500
    flash("Beklenmeyen bir hata oluştu.", "error")
    return redirect(url_for("home")), 500

# Flask-Login yapılandırması
login_manager = LoginManager()
login_manager.init_app(app)
login_manager.login_view = 'login'
login_manager.login_message = 'Bu sayfayı görmek için giriş yapmalısınız.'

UNAUTHORIZED_MESSAGE = 'Bu işlem için giriş yapmalısınız.'


@login_manager.unauthorized_handler
def unauthorized():
    """API / fetch isteklerinde JSON 401, sayfa isteklerinde login'e yönlendirme."""
    if wants_json_response():
        return jsonify({
            'error': UNAUTHORIZED_MESSAGE,
            'message': UNAUTHORIZED_MESSAGE,
            'code': 'UNAUTHORIZED',
        }), 401
    flash(login_manager.login_message, 'info')
    return redirect(url_for('login', next=request.full_path if request.query_string else request.path))

# Auth modülünü import et ve bcrypt'i başlat
from auth import User, bcrypt, setup_users_table, setup_user_portfolios_table, setup_leaderboard_table
bcrypt.init_app(app)

# Kullanıcı tablolarını oluştur
setup_users_table()
setup_user_portfolios_table()
setup_leaderboard_table()

from performance_tracker import setup_performance_tables
from portfolio_performance_tracker import setup_portfolio_performance_table, backfill_portfolio_performance
from db.migrate_legacy import migrate_legacy_data
import threading

setup_performance_tables()
setup_portfolio_performance_table()
migrate_legacy_data()

def _startup_backfill():
    try:
        backfill_portfolio_performance(lookback_days=30)
    except Exception as e:
        logger.warning("Startup backfill hatasi: %s", e)

threading.Thread(target=_startup_backfill, daemon=True).start()

@login_manager.user_loader
def load_user(user_id):
    return User.get_by_session_id(user_id)

DB_NAME = DB_PATH

from routes import register_all

register_all(app)

# GitHub Actions'ın yayınladığı tahmin verisini (tahmin-verisi dalı) periyodik olarak çek.
# MARKET_SYNC_ENABLED=0 ile kapatılır (testlerde varsayılan kapalı). Bkz. market_sync.py
import market_sync

market_sync.start_scheduler(app)

# --- 6. Sunucuyu Çalıştırma ---
# Geliştirme: `python app.py` (Flask geliştirme sunucusu).
# Üretim: `python wsgi.py` (waitress) — bkz. DEPLOY.md
if __name__ == '__main__':
    app.run(debug=FLASK_DEBUG, use_reloader=False)
