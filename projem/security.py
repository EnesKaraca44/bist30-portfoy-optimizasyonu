"""Uygulama güvenlik yardımcıları (harici bağımlılık olmadan, sadece stdlib).

- Oturum tabanlı CSRF koruması (form alanı `csrf_token` veya `X-CSRFToken` başlığı)
- Kayan pencere hız sınırlayıcı (login / register brute-force): bellek içi (varsayılan)
  veya çok süreçli dağıtım için SQLite tabanlı (RATE_LIMIT_BACKEND=sqlite)
- Dağıtım ayarları: reverse proxy (TRUST_PROXY -> ProxyFix), güvenli çerez (SESSION_COOKIE_SECURE)
- JSON yanıt beklentisi tespiti (API / fetch istekleri için)
- Basit kayıt doğrulamaları (e-posta formatı, şifre uzunluğu)
"""
import hmac
import logging
import os
import re
import secrets
import sqlite3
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


class SQLiteSlidingWindowLimiter:
    """SQLite tabanlı kayan pencere sayaç — çok süreçli dağıtımlar için.

    SlidingWindowLimiter ile aynı arayüz (retry_after / is_limited / hit / reset / clear).
    Tüm süreçler aynı dosyayı paylaştığı için sınır süreçler arasında ortaktır.

    - Her işlem kendi kısa ömürlü bağlantısını açar (thread-safe); yazmalar
      ``BEGIN IMMEDIATE`` işlemi içinde yapılır, kilit beklemesi ``busy_timeout`` ile.
    - Zaman damgaları duvar saatidir (time.time): monotonic saat süreçler arasında ortak değildir.
    - ``scope`` aynı tabloyu paylaşan farklı sınırlayıcıları ayırır (ör. 'login', 'register').
    - Süresi dolan kayıtlar ``cleanup_interval`` saniyede bir toplu silinir.
    - Veritabanı hatasında istek engellenmez (fail-open) ve hata loglanır: sınırlayıcı
      deposundaki bir arıza girişleri tamamen kilitlememelidir.
    """

    TABLE = 'rate_limit_hits'

    def __init__(self, limit, window_seconds, scope, db_path=None,
                 busy_timeout=5.0, cleanup_interval=300.0, clock=None):
        self.limit = int(limit)
        self.window = float(window_seconds)
        self.scope = str(scope)
        self._db_path = db_path
        self.busy_timeout = float(busy_timeout)
        self.cleanup_interval = float(cleanup_interval)
        self._clock = clock
        self._schema_ready = False
        self._schema_lock = threading.Lock()
        self._last_cleanup = 0.0

    # --- yardımcılar ---------------------------------------------------

    def _now(self):
        return self._clock() if self._clock is not None else time.time()

    @property
    def db_path(self):
        if self._db_path:
            return self._db_path
        env_path = os.environ.get('RATE_LIMIT_DB')
        if env_path:
            return env_path
        from config import DB_PATH  # geç import: modül yüklenirken DB'ye dokunma
        return DB_PATH

    def _connect(self):
        conn = sqlite3.connect(self.db_path, timeout=self.busy_timeout, isolation_level=None)
        conn.execute(f'PRAGMA busy_timeout = {int(self.busy_timeout * 1000)}')
        self._ensure_schema(conn)
        return conn

    def _ensure_schema(self, conn):
        if self._schema_ready:
            return
        with self._schema_lock:
            if self._schema_ready:
                return
            conn.execute(
                f'CREATE TABLE IF NOT EXISTS {self.TABLE} ('
                ' scope TEXT NOT NULL,'
                ' key TEXT NOT NULL,'
                ' ts REAL NOT NULL)'
            )
            conn.execute(
                f'CREATE INDEX IF NOT EXISTS idx_{self.TABLE}_scope_key_ts '
                f'ON {self.TABLE}(scope, key, ts)'
            )
            self._schema_ready = True

    def _maybe_cleanup(self, conn, now):
        """Bu scope'taki tüm süresi dolmuş kayıtları sil (açık işlem içinde çağrılır)."""
        if now - self._last_cleanup < self.cleanup_interval:
            return
        conn.execute(f'DELETE FROM {self.TABLE} WHERE scope = ? AND ts <= ?',
                     (self.scope, now - self.window))
        self._last_cleanup = now

    def _log_failure(self, action, exc):
        logger.error("Hiz sinirlayici deposu hatasi (%s, scope=%s, db=%s): %s",
                     action, self.scope, self._db_path or os.environ.get('RATE_LIMIT_DB') or 'app-db', exc)

    # --- arayüz ----------------------------------------------------------

    def retry_after(self, key):
        """Limit aşıldıysa kaç saniye beklenmesi gerektiğini, aşılmadıysa 0 döndürür."""
        now = self._now()
        try:
            conn = self._connect()
            try:
                rows = conn.execute(
                    f'SELECT ts FROM {self.TABLE} WHERE scope = ? AND key = ? AND ts > ? ORDER BY ts',
                    (self.scope, key, now - self.window),
                ).fetchall()
            finally:
                conn.close()
        except sqlite3.Error as exc:
            self._log_failure('retry_after', exc)
            return 0
        if len(rows) < self.limit:
            return 0
        # Sayının limitin altına inmesi için düşmesi gereken kaydın zamanı
        pivot = rows[len(rows) - self.limit][0]
        return max(1, int(pivot + self.window - now) + 1)

    def is_limited(self, key):
        return self.retry_after(key) > 0

    def hit(self, key):
        now = self._now()
        try:
            conn = self._connect()
            try:
                conn.execute('BEGIN IMMEDIATE')
                try:
                    conn.execute(f'DELETE FROM {self.TABLE} WHERE scope = ? AND key = ? AND ts <= ?',
                                 (self.scope, key, now - self.window))
                    conn.execute(f'INSERT INTO {self.TABLE} (scope, key, ts) VALUES (?, ?, ?)',
                                 (self.scope, key, now))
                    count = conn.execute(
                        f'SELECT COUNT(*) FROM {self.TABLE} WHERE scope = ? AND key = ?',
                        (self.scope, key),
                    ).fetchone()[0]
                    self._maybe_cleanup(conn, now)
                    conn.execute('COMMIT')
                except BaseException:
                    conn.execute('ROLLBACK')
                    raise
            finally:
                conn.close()
        except sqlite3.Error as exc:
            self._log_failure('hit', exc)
            return 0
        return int(count)

    def _delete(self, where, params, action):
        try:
            conn = self._connect()
            try:
                conn.execute(f'DELETE FROM {self.TABLE} WHERE {where}', params)
            finally:
                conn.close()
        except sqlite3.Error as exc:
            self._log_failure(action, exc)

    def reset(self, key):
        self._delete('scope = ? AND key = ?', (self.scope, key), 'reset')

    def clear(self):
        self._delete('scope = ?', (self.scope,), 'clear')

    def cleanup(self):
        """Süresi dolan kayıtları hemen sil (zamanlanmış bakım / testler için)."""
        self._last_cleanup = 0.0
        now = self._now()
        try:
            conn = self._connect()
            try:
                conn.execute('BEGIN IMMEDIATE')
                self._maybe_cleanup(conn, now)
                conn.execute('COMMIT')
            finally:
                conn.close()
        except sqlite3.Error as exc:
            self._log_failure('cleanup', exc)


RATE_LIMIT_BACKENDS = ('memory', 'sqlite')


def rate_limit_backend():
    """RATE_LIMIT_BACKEND ortam değişkeni: 'memory' (varsayılan) veya 'sqlite'."""
    backend = (os.environ.get('RATE_LIMIT_BACKEND') or 'memory').strip().lower()
    if backend not in RATE_LIMIT_BACKENDS:
        logger.warning("Bilinmeyen RATE_LIMIT_BACKEND=%r; 'memory' kullaniliyor.", backend)
        return 'memory'
    return backend


def make_limiter(name, limit, window_seconds, backend=None, **kwargs):
    """Yapılandırmaya göre hız sınırlayıcı üretir.

    ``name`` SQLite deposunda scope olarak kullanılır ve uygulama genelinde benzersiz
    olmalıdır. Çok süreçli dağıtımda (ör. birden fazla waitress/gunicorn süreci)
    RATE_LIMIT_BACKEND=sqlite ayarlayın; depo dosyası RATE_LIMIT_DB ile seçilir
    (verilmezse uygulama veritabanındaki ``rate_limit_hits`` tablosu kullanılır).
    """
    backend = (backend or rate_limit_backend()).strip().lower()
    if backend == 'sqlite':
        return SQLiteSlidingWindowLimiter(limit, window_seconds, scope=name, **kwargs)
    return SlidingWindowLimiter(limit, window_seconds)


# Login: aynı IP + e-posta için 15 dakikada 5 başarısız deneme
login_limiter = make_limiter('login', limit=5, window_seconds=15 * 60)
# Login: tek IP'den (farklı e-postalarla) 15 dakikada en fazla 30 başarısız deneme
login_ip_limiter = make_limiter('login_ip', limit=30, window_seconds=15 * 60)
# Kayıt: IP başına saatte 10 kayıt denemesi
register_limiter = make_limiter('register', limit=10, window_seconds=60 * 60)


def client_ip():
    # Proxy arkasında TRUST_PROXY ayarlanmalıdır: apply_deployment_config ProxyFix ile
    # remote_addr'ı X-Forwarded-For'dan düzeltir (aksi halde tüm istekler proxy IP'sinden gelir).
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


def _env_truthy(value):
    return str(value or '').strip().lower() in ('1', 'true', 'yes', 'on', 'evet')


def apply_deployment_config(app, environ=None):
    """Üretim dağıtım ayarlarını ortam değişkenlerinden uygular.

    TRUST_PROXY=<n>          Uygulama n adet reverse proxy (nginx, Caddy, IIS ARR...) arkasında.
                             app.wsgi_app werkzeug ProxyFix ile sarılır (x_for/x_proto/x_host=n);
                             böylece request.remote_addr (hız sınırlama, loglar) ve
                             https şeması doğru olur. Proxy yokken AYARLAMAYIN: istemci
                             X-Forwarded-For ile IP'sini taklit edebilir.
    SESSION_COOKIE_SECURE=1  Oturum ve "beni hatırla" çerezleri yalnızca HTTPS üzerinden gönderilir.

    Uygulanan ayarları sözlük olarak döndürür (loglama / test için).
    """
    env = os.environ if environ is None else environ
    applied = {}

    raw_proxy = str(env.get('TRUST_PROXY') or '').strip()
    if raw_proxy:
        try:
            hops = int(raw_proxy)
        except ValueError:
            hops = 1 if _env_truthy(raw_proxy) else 0
            if not hops:
                logger.warning("Gecersiz TRUST_PROXY=%r (sayi bekleniyor); ProxyFix uygulanmadi.", raw_proxy)
        if hops > 0:
            from werkzeug.middleware.proxy_fix import ProxyFix
            if not isinstance(app.wsgi_app, ProxyFix):
                app.wsgi_app = ProxyFix(app.wsgi_app, x_for=hops, x_proto=hops, x_host=hops)
            applied['trust_proxy'] = hops

    if _env_truthy(env.get('SESSION_COOKIE_SECURE')):
        app.config.update(
            SESSION_COOKIE_SECURE=True,
            REMEMBER_COOKIE_SECURE=True,
            PREFERRED_URL_SCHEME='https',
        )
        applied['session_cookie_secure'] = True

    if applied:
        logger.info("Dagitim ayarlari uygulandi: %s", applied)
    return applied
