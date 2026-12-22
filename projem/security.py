"""Uygulama güvenlik yardımcıları (harici bağımlılık olmadan, sadece stdlib).

- Oturum tabanlı CSRF koruması (form alanı `csrf_token` veya `X-CSRFToken` başlığı)
- Bellek içi, thread-safe kayan pencere hız sınırlayıcı (login / register brute-force)
- JSON yanıt beklentisi tespiti (API / fetch istekleri için)
- Basit kayıt doğrulamaları (e-posta formatı, şifre uzunluğu)
"""
import hmac
import logging
import re
import secrets
import threading
import time
from collections import deque

from flask import jsonify, request, session

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# JSON yanıt beklentisi
# ---------------------------------------------------------------------------

JSON_PATH_PREFIXES = ('/api/', '/optimize', '/update_performance', '/get_', '/check_')


def wants_json_response():
    """İstek bir API / fetch çağrısı mı? (HTML yerine JSON hata döndürmek için)"""
    path = request.path or ''
    if path.startswith(JSON_PATH_PREFIXES):
        return True
    if request.is_json:
        return True
    if request.headers.get('X-Requested-With', '').lower() == 'xmlhttprequest':
        return True
    accept = request.accept_mimetypes
    if accept.accept_json and not accept.accept_html:
        return True
    if accept.best == 'application/json':
        return True
    return False


# ---------------------------------------------------------------------------
# CSRF
# ---------------------------------------------------------------------------

CSRF_SESSION_KEY = '_csrf_token'
CSRF_FORM_FIELD = 'csrf_token'
CSRF_HEADER = 'X-CSRFToken'
CSRF_PROTECTED_METHODS = frozenset({'POST', 'PUT', 'PATCH', 'DELETE'})
CSRF_ERROR_MESSAGE = 'Güvenlik doğrulaması başarısız oldu (CSRF). Lütfen sayfayı yenileyip tekrar deneyin.'

_CSRF_ERROR_PAGE = """<!DOCTYPE html>
<html lang="tr">
<head><meta charset="UTF-8"><title>Geçersiz İstek</title></head>
<body style="font-family: sans-serif; background:#0f172a; color:#e2e8f0; display:flex; align-items:center; justify-content:center; min-height:100vh; margin:0;">
  <div style="max-width:480px; text-align:center; padding:32px; background:#1e293b; border-radius:12px;">
    <h1 style="font-size:1.4rem;">Oturum doğrulaması başarısız</h1>
    <p>{message}</p>
    <p><a href="{back}" style="color:#38bdf8;">Geri dön ve tekrar dene</a></p>
  </div>
</body>
</html>"""


def generate_csrf_token():
    """Oturuma bağlı CSRF token'ı döndürür (yoksa oluşturur)."""
    token = session.get(CSRF_SESSION_KEY)
    if not token:
        token = secrets.token_urlsafe(32)
        session[CSRF_SESSION_KEY] = token
    return token


def _submitted_csrf_token():
    token = request.headers.get(CSRF_HEADER)
    if token:
        return token
    # request.form yalnızca form-encoded / multipart gövdelerde doludur
    return request.form.get(CSRF_FORM_FIELD)


def _csrf_failure_response():
    logger.warning("CSRF doğrulaması başarısız: %s %s (ip=%s)",
                   request.method, request.path, request.remote_addr)
    if wants_json_response():
        return jsonify({'error': CSRF_ERROR_MESSAGE, 'message': CSRF_ERROR_MESSAGE, 'code': 'CSRF_FAILED'}), 400
    back = request.path if request.path.startswith('/') and not request.path.startswith('//') else '/'
    html = _CSRF_ERROR_PAGE.format(message=CSRF_ERROR_MESSAGE, back=back)
    return html, 400, {'Content-Type': 'text/html; charset=utf-8'}


def csrf_exempt(view):
    """Bir view fonksiyonunu CSRF kontrolünden muaf tutar (ör. harici webhook).

    @app.route satırının ALTINA yazılmalıdır.
    """
    view._csrf_exempt = True
    return view


def _csrf_protect():
    from flask import current_app
    if not current_app.config.get('CSRF_ENABLED', True):
        return None
    if request.method not in CSRF_PROTECTED_METHODS:
        return None
    endpoint = request.endpoint or ''
    view = current_app.view_functions.get(endpoint)
    if view is not None and getattr(view, '_csrf_exempt', False):
        return None

    expected = session.get(CSRF_SESSION_KEY)
    submitted = _submitted_csrf_token()
    if not expected or not submitted:
        return _csrf_failure_response()
    if not hmac.compare_digest(str(expected).encode('utf-8'), str(submitted).encode('utf-8')):
        return _csrf_failure_response()
    return None


# ---------------------------------------------------------------------------
# Hız sınırlayıcı
# ---------------------------------------------------------------------------

class SlidingWindowLimiter:
    """Bellek içi, thread-safe kayan pencere sayaç.

    Tek süreçli çalıştırma için uygundur; çok süreçli (gunicorn -w N) dağıtımda
    her süreç kendi sayacını tutar.
    """

    def __init__(self, limit, window_seconds, max_keys=10000):
        self.limit = int(limit)
        self.window = float(window_seconds)
        self.max_keys = int(max_keys)
        self._hits = {}
        self._lock = threading.Lock()

    def _prune(self, dq, now):
        cutoff = now - self.window
        while dq and dq[0] <= cutoff:
            dq.popleft()

    def _maybe_cleanup(self, now):
        if len(self._hits) <= self.max_keys:
            return
        for key in list(self._hits.keys()):
            dq = self._hits[key]
            self._prune(dq, now)
            if not dq:
                del self._hits[key]

    def retry_after(self, key):
        """Limit aşıldıysa kaç saniye beklenmesi gerektiğini, aşılmadıysa 0 döndürür."""
        now = time.monotonic()
        with self._lock:
            dq = self._hits.get(key)
            if not dq:
                return 0
            self._prune(dq, now)
            if len(dq) < self.limit:
                if not dq:
                    self._hits.pop(key, None)
                return 0
            return max(1, int(dq[0] + self.window - now) + 1)

    def is_limited(self, key):
        return self.retry_after(key) > 0

    def hit(self, key):
        now = time.monotonic()
        with self._lock:
            dq = self._hits.get(key)
            if dq is None:
                self._maybe_cleanup(now)
                dq = self._hits[key] = deque()
            self._prune(dq, now)
            dq.append(now)
            return len(dq)

    def reset(self, key):
        with self._lock:
            self._hits.pop(key, None)

    def clear(self):
        with self._lock:
            self._hits.clear()


# Login: aynı IP + e-posta için 15 dakikada 5 başarısız deneme
login_limiter = SlidingWindowLimiter(limit=5, window_seconds=15 * 60)
# Login: tek IP'den (farklı e-postalarla) 15 dakikada en fazla 30 başarısız deneme
login_ip_limiter = SlidingWindowLimiter(limit=30, window_seconds=15 * 60)
# Kayıt: IP başına saatte 10 kayıt denemesi
register_limiter = SlidingWindowLimiter(limit=10, window_seconds=60 * 60)


def client_ip():
    # Not: Proxy arkasında çalıştırılacaksa werkzeug ProxyFix ile remote_addr düzeltilmelidir.
    return request.remote_addr or 'unknown'


def login_key(email):
    return f"{client_ip()}|{(email or '').strip().lower()}"


def format_wait(seconds):
    minutes = max(1, (int(seconds) + 59) // 60)
    return f"{minutes} dakika"


# ---------------------------------------------------------------------------
# Kayıt doğrulamaları
# ---------------------------------------------------------------------------

PASSWORD_MIN_LENGTH = 8
PASSWORD_MAX_LENGTH = 128
_EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9](?:[A-Za-z0-9\-]*[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9\-]*[A-Za-z0-9])?)*\.[A-Za-z]{2,}$")


def is_valid_email(email):
    if not email or len(email) > 254:
        return False
    return bool(_EMAIL_RE.match(email))


def validate_password(password):
    """Geçersizse Türkçe hata mesajı, geçerliyse None döndürür."""
    if not password or len(password) < PASSWORD_MIN_LENGTH:
        return f'Şifre en az {PASSWORD_MIN_LENGTH} karakter olmalıdır.'
    if len(password) > PASSWORD_MAX_LENGTH:
        return f'Şifre en fazla {PASSWORD_MAX_LENGTH} karakter olabilir.'
    return None


# ---------------------------------------------------------------------------
# Kurulum
# ---------------------------------------------------------------------------

def init_security(app):
    """CSRF korumasını ve Jinja yardımcılarını uygulamaya bağlar."""
    app.config.setdefault('CSRF_ENABLED', True)
    app.jinja_env.globals['csrf_token'] = generate_csrf_token
    app.before_request(_csrf_protect)
