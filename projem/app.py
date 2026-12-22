import logging

from flask import Flask, request, jsonify, redirect, url_for, flash
from flask_login import LoginManager

from config import DB_PATH, SECRET_KEY, FLASK_DEBUG

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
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
from security import init_security, wants_json_response
init_security(app)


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
    return User.get_by_id(int(user_id))

DB_NAME = DB_PATH

from routes import register_all

register_all(app)

# --- 6. Sunucuyu Çalıştırma ---
if __name__ == '__main__':
    app.run(debug=FLASK_DEBUG, use_reloader=False)
