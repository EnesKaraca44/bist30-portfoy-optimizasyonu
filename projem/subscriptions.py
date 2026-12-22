"""
Abonelik (Premium) altyapısı — ödeme sağlayıcısı OLMADAN.

Şimdilik Premium, yönetici panelinden (/admin) veya scripts/promote_premium.py ile
elle verilir; online ödeme entegrasyonu sonradan bu modülün üzerine eklenebilir
(ör. ödeme webhook'u -> grant_premium(user_id, days=30, plan="monthly")).

Şema (idempotent, ensure_schema):
  - users.premium_until  TEXT (ISO-8601 UTC, "YYYY-MM-DDTHH:MM:SSZ"), NULL olabilir.
    is_premium=1 ve premium_until NULL  => SÜRESİZ premium (mevcut premium kullanıcılar
    bu şekilde çalışmaya devam eder).
  - subscription_events: denetim kaydı (grant / revoke / extend / expire / admin_on / admin_off).

Süre dolumu: expire_overdue() süresi geçmiş premium kullanıcıların is_premium'unu 0 yapar
ve 'expire' olayı yazar. init_app() bunu açılışta çalıştırır ve bir before_request
kancasıyla en fazla N dakikada bir (thread-safe, kısıtlanmış) tekrarlar; böylece auth.py'ye
dokunmadan süresi biten kullanıcı Premium'u kaybeder.
"""
import logging
import os
import threading
import time
from datetime import date, datetime, timedelta, timezone

from db.schema import get_connection

logger = logging.getLogger(__name__)

ISO_FORMAT = "%Y-%m-%dT%H:%M:%SZ"

ACTION_GRANT = "grant"
ACTION_REVOKE = "revoke"
ACTION_EXTEND = "extend"
ACTION_EXPIRE = "expire"
ACTION_ADMIN_ON = "admin_on"
ACTION_ADMIN_OFF = "admin_off"

ACTION_LABELS = {
    ACTION_GRANT: "Premium verildi",
    ACTION_REVOKE: "Premium kaldırıldı",
    ACTION_EXTEND: "Premium uzatıldı",
    ACTION_EXPIRE: "Süresi doldu",
    ACTION_ADMIN_ON: "Admin yapıldı",
    ACTION_ADMIN_OFF: "Admin yetkisi alındı",
}

# Süre dolumu kontrolünün en sık çalışma aralığı (dakika). Ortam değişkeniyle değiştirilebilir.
try:
    EXPIRE_CHECK_INTERVAL_SECONDS = max(
        0.0, float(os.environ.get("SUBSCRIPTION_EXPIRE_CHECK_MINUTES", "5")) * 60.0
    )
except ValueError:
    EXPIRE_CHECK_INTERVAL_SECONDS = 300.0


class SubscriptionError(ValueError):
    """Geçersiz abonelik işlemi (kullanıcı yok, geçersiz süre vb.)."""


# ---------------------------------------------------------------------------
# Zaman yardımcıları
# ---------------------------------------------------------------------------

def utcnow():
    """Şu anki UTC zamanı (saniye hassasiyetinde, tz-aware). Testlerde patch'lenebilir."""
    return datetime.now(timezone.utc).replace(microsecond=0)


def to_iso(dt):
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime(ISO_FORMAT)


def parse_iso(value):
    """ISO metnini tz-aware UTC datetime'a çevirir; geçersizse None."""
    if not value:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def coerce_until(until):
    """
    until değerini UTC datetime'a çevirir.
    - datetime -> olduğu gibi (tz yoksa UTC kabul edilir)
    - date veya "YYYY-MM-DD" -> o günün sonu (23:59:59 UTC)
    - ISO datetime metni -> parse edilir
    """
    if until is None:
        return None
    if isinstance(until, datetime):
        return until if until.tzinfo else until.replace(tzinfo=timezone.utc)
    if isinstance(until, date):
        return datetime(until.year, until.month, until.day, 23, 59, 59, tzinfo=timezone.utc)
    text = str(until).strip()
    if len(text) == 10:
        try:
            d = datetime.strptime(text, "%Y-%m-%d").date()
        except ValueError as exc:
            raise SubscriptionError(f"Geçersiz tarih: {until}") from exc
        return datetime(d.year, d.month, d.day, 23, 59, 59, tzinfo=timezone.utc)
    dt = parse_iso(text)
    if dt is None:
        raise SubscriptionError(f"Geçersiz tarih: {until}")
    return dt


def _validate_days(days):
    try:
        days = int(days)
    except (TypeError, ValueError) as exc:
        raise SubscriptionError(f"Geçersiz gün sayısı: {days}") from exc
    if days <= 0 or days > 3650:
        raise SubscriptionError("Gün sayısı 1 ile 3650 arasında olmalıdır.")
    return days


# ---------------------------------------------------------------------------
# Şema
# ---------------------------------------------------------------------------

_SCHEMA_LOCK = threading.Lock()
_SCHEMA_READY = set()  # şeması hazırlanmış DB yolları


def _db_key(conn):
    try:
        row = conn.execute("PRAGMA database_list").fetchone()
        return row[2] if row else None
    except Exception:
        return None


def ensure_schema(conn=None):
    """users.premium_until kolonu ve subscription_events tablosunu (yoksa) oluşturur."""
    close_after = conn is None
    if conn is None:
        conn = get_connection()
    try:
        key = _db_key(conn)
        if key and key in _SCHEMA_READY:
            return
        with _SCHEMA_LOCK:
            cols = {row[1] for row in conn.execute("PRAGMA table_info(users)")}
            if not cols:
                # users tablosu henüz yok (auth.setup_users_table çalışmamış) — sonra tekrar denenir
                return
            if "premium_until" not in cols:
                try:
                    conn.execute("ALTER TABLE users ADD COLUMN premium_until TEXT")
                except Exception as exc:  # eşzamanlı ekleme
                    if "duplicate column" not in str(exc).lower():
                        raise
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS subscription_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    action TEXT NOT NULL,
                    plan TEXT,
                    until TEXT,
                    actor_user_id INTEGER,
                    note TEXT,
                    created_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_subscription_events_user "
                "ON subscription_events (user_id, created_at)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_subscription_events_created "
                "ON subscription_events (created_at)"
            )
            conn.commit()
            if key:
                _SCHEMA_READY.add(key)
    finally:
        if close_after:
            conn.close()


def _connect():
    conn = get_connection()
    ensure_schema(conn)
    return conn


def _log_event(conn, user_id, action, plan=None, until=None, actor_user_id=None, note=None, now=None):
    conn.execute(
        "INSERT INTO subscription_events (user_id, action, plan, until, actor_user_id, note, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            int(user_id), action, plan, until,
            int(actor_user_id) if actor_user_id is not None else None,
            (note or None) and str(note)[:500],
            to_iso(now or utcnow()),
        ),
    )


def _fetch_user(conn, user_id):
    row = conn.execute(
        "SELECT id, email, is_premium, is_admin, premium_until FROM users WHERE id = ?",
        (int(user_id),),
    ).fetchone()
    if row is None:
        raise SubscriptionError(f"Kullanıcı bulunamadı (id={user_id}).")
    return row


# ---------------------------------------------------------------------------
# Sorgular
# ---------------------------------------------------------------------------

def _build_subscription(row, now=None):
    user_id, email, is_premium, is_admin, premium_until = row
    now = now or utcnow()
    until_dt = parse_iso(premium_until)
    flagged = bool(is_premium)
    unlimited = flagged and until_dt is None
    expired_pending = flagged and until_dt is not None and until_dt < now
    active = flagged and not expired_pending
    days_left = None
    if active and until_dt is not None:
        days_left = max(0, int((until_dt - now).total_seconds() // 86400))
    return {
        "user_id": user_id,
        "email": email,
        "is_premium": flagged,
        "is_admin": bool(is_admin),
        "active": active,                      # şu anda geçerli premium mu
        "has_access": active or bool(is_admin),  # premium özelliklere erişim
        "unlimited": unlimited,
        "premium_until": premium_until,
        "premium_until_display": until_dt.strftime("%d.%m.%Y") if until_dt else None,
        "days_left": days_left,
        "expired": (until_dt is not None and until_dt < now),
    }


def get_subscription(user_id, now=None):
    """Kullanıcının abonelik durumunu sözlük olarak döndürür (kullanıcı yoksa None)."""
    conn = _connect()
    try:
        row = conn.execute(
            "SELECT id, email, is_premium, is_admin, premium_until FROM users WHERE id = ?",
            (int(user_id),),
        ).fetchone()
        return _build_subscription(row, now) if row else None
    finally:
        conn.close()


def find_user_id_by_email(email):
    conn = _connect()
    try:
        row = conn.execute(
            "SELECT id FROM users WHERE lower(email) = lower(?)", ((email or "").strip(),)
        ).fetchone()
        return row[0] if row else None
    finally:
        conn.close()


def list_events(user_id=None, limit=50):
    """Son abonelik olaylarını (e-postalarla birlikte) yeniden eskiye döndürür."""
    limit = max(1, min(int(limit or 50), 500))
    conn = _connect()
    try:
        sql = (
            "SELECT e.id, e.user_id, u.email, e.action, e.plan, e.until, e.actor_user_id, "
            "a.email, e.note, e.created_at "
            "FROM subscription_events e "
            "LEFT JOIN users u ON u.id = e.user_id "
            "LEFT JOIN users a ON a.id = e.actor_user_id "
        )
        params = []
        if user_id is not None:
            sql += "WHERE e.user_id = ? "
            params.append(int(user_id))
        sql += "ORDER BY e.id DESC LIMIT ?"
        params.append(limit)
        rows = conn.execute(sql, params).fetchall()
    finally:
        conn.close()
    events = []
    for r in rows:
        events.append({
            "id": r[0], "user_id": r[1], "email": r[2], "action": r[3],
            "action_label": ACTION_LABELS.get(r[3], r[3]), "plan": r[4], "until": r[5],
            "actor_user_id": r[6], "actor_email": r[7], "note": r[8], "created_at": r[9],
        })
    return events


# ---------------------------------------------------------------------------
# İşlemler
# ---------------------------------------------------------------------------

def grant_premium(user_id, days=None, until=None, actor_user_id=None, note=None, plan=None):
    """
    Premium ver. days veya until verilirse süreli, ikisi de None ise SÜRESİZ.
    Mevcut süre ne olursa olsun yeni bitiş tarihi ayarlanır (uzatmak için extend_premium).
    """
    if days is not None and until is not None:
        raise SubscriptionError("days ve until birlikte verilemez.")
    now = utcnow()
    if days is not None:
        until_dt = now + timedelta(days=_validate_days(days))
    else:
        until_dt = coerce_until(until)
        if until_dt is not None and until_dt <= now:
            raise SubscriptionError("Bitiş tarihi gelecekte olmalıdır.")
    until_iso = to_iso(until_dt)
    if plan is None:
        plan = f"{int(days)}d" if days is not None else ("custom" if until_dt else "unlimited")

    conn = _connect()
    try:
        _fetch_user(conn, user_id)
        conn.execute(
            "UPDATE users SET is_premium = 1, premium_until = ? WHERE id = ?",
            (until_iso, int(user_id)),
        )
        _log_event(conn, user_id, ACTION_GRANT, plan, until_iso, actor_user_id, note, now)
        conn.commit()
    finally:
        conn.close()
    return get_subscription(user_id)


def extend_premium(user_id, days, actor_user_id=None, note=None, plan=None):
    """
    Premium süresini days gün uzat. Aktif süreli premium ise mevcut bitişe eklenir;
    premium değilse / süresi dolmuşsa bugünden başlar. Süresiz premium süresiz kalır.
    """
    days = _validate_days(days)
    now = utcnow()
    conn = _connect()
    try:
        _, _, is_premium, _, premium_until = _fetch_user(conn, user_id)
        current = parse_iso(premium_until)
        if is_premium and current is None:
            new_iso = None  # süresiz: değişiklik yok
            note = ((note + " — ") if note else "") + "süresiz premium; süre değişmedi"
        else:
            base = current if (is_premium and current is not None and current > now) else now
            new_iso = to_iso(base + timedelta(days=days))
            conn.execute(
                "UPDATE users SET is_premium = 1, premium_until = ? WHERE id = ?",
                (new_iso, int(user_id)),
            )
        _log_event(conn, user_id, ACTION_EXTEND, plan or f"+{days}d", new_iso, actor_user_id, note, now)
        conn.commit()
    finally:
        conn.close()
    return get_subscription(user_id)


def revoke_premium(user_id, actor_user_id=None, note=None):
    """Premium'u hemen kaldır (premium_until temizlenir)."""
    now = utcnow()
    conn = _connect()
    try:
        _fetch_user(conn, user_id)
        conn.execute(
            "UPDATE users SET is_premium = 0, premium_until = NULL WHERE id = ?", (int(user_id),)
        )
        _log_event(conn, user_id, ACTION_REVOKE, None, None, actor_user_id, note, now)
        conn.commit()
    finally:
        conn.close()
    return get_subscription(user_id)


def set_admin(user_id, is_admin, actor_user_id=None, note=None):
    """Admin yetkisini ver/al ve denetim kaydı yaz. Kişi kendi yetkisini alamaz."""
    if not is_admin and actor_user_id is not None and int(actor_user_id) == int(user_id):
        raise SubscriptionError("Kendi admin yetkinizi kaldıramazsınız.")
    conn = _connect()
    try:
        _fetch_user(conn, user_id)
        conn.execute("UPDATE users SET is_admin = ? WHERE id = ?", (1 if is_admin else 0, int(user_id)))
        _log_event(conn, user_id, ACTION_ADMIN_ON if is_admin else ACTION_ADMIN_OFF,
                   None, None, actor_user_id, note)
        conn.commit()
    finally:
        conn.close()
    return get_subscription(user_id)


def expire_overdue(now=None):
    """Süresi geçmiş premium kullanıcıların premium'unu kapatır; kapatılan kullanıcı sayısını döndürür."""
    now = now or utcnow()
    now_iso = to_iso(now)
    conn = _connect()
    try:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(users)")}
        if "premium_until" not in cols:
            return 0
        rows = conn.execute(
            "SELECT id, premium_until FROM users "
            "WHERE is_premium = 1 AND premium_until IS NOT NULL AND premium_until <> '' "
            "AND premium_until < ?",
            (now_iso,),
        ).fetchall()
        expired = 0
        for user_id, until in rows:
            # Metin karşılaştırması format farklılıklarında yanıltmasın diye ayrıca parse et
            until_dt = parse_iso(until)
            if until_dt is not None and until_dt >= now:
                continue
            cur = conn.execute(
                "UPDATE users SET is_premium = 0 WHERE id = ? AND is_premium = 1", (user_id,)
            )
            if cur.rowcount:
                _log_event(conn, user_id, ACTION_EXPIRE, None, until, None,
                           "otomatik: abonelik süresi doldu", now)
                expired += 1
        conn.commit()
    finally:
        conn.close()
    if expired:
        logger.info("Abonelik suresi dolan %d kullanicinin premium erisimi kapatildi.", expired)
    return expired


# ---------------------------------------------------------------------------
# Kısıtlanmış (throttled) periyodik kontrol + Flask entegrasyonu
# ---------------------------------------------------------------------------

_THROTTLE_LOCK = threading.Lock()
_last_expire_check = None  # time.monotonic() değeri


def reset_throttle():
    """Bir sonraki maybe_expire_overdue çağrısının hemen çalışmasını sağlar (testler için)."""
    global _last_expire_check
    with _THROTTLE_LOCK:
        _last_expire_check = None


def maybe_expire_overdue(interval_seconds=None):
    """
    expire_overdue'yu en fazla interval_seconds'ta bir çalıştırır (thread-safe).
    Çalıştıysa dolan kullanıcı sayısını, atlandıysa None döndürür. Hata isteği bozmaz.
    """
    global _last_expire_check
    interval = EXPIRE_CHECK_INTERVAL_SECONDS if interval_seconds is None else float(interval_seconds)
    if not _THROTTLE_LOCK.acquire(blocking=False):
        return None  # başka bir thread zaten kontrol ediyor
    try:
        now = time.monotonic()
        if _last_expire_check is not None and (now - _last_expire_check) < interval:
            return None
        _last_expire_check = now
        try:
            return expire_overdue()
        except Exception as exc:
            logger.warning("Abonelik suresi kontrolu basarisiz: %s", exc)
            return None
    finally:
        _THROTTLE_LOCK.release()


def _before_request_hook():
    maybe_expire_overdue()


def init_app(app):
    """Şemayı hazırlar, açılışta süresi dolanları kapatır, periyodik kancayı bağlar (idempotent)."""
    if app.extensions.get("subscriptions"):
        return
    app.extensions["subscriptions"] = True
    try:
        ensure_schema()
        expire_overdue()
    except Exception as exc:
        logger.warning("Abonelik altyapisi baslatilamadi: %s", exc)
    global _last_expire_check
    with _THROTTLE_LOCK:
        _last_expire_check = time.monotonic()
    app.before_request(_before_request_hook)
