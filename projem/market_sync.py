"""
Piyasa verisi senkronizasyonu — GitHub Actions'ın ürettiği tahminleri uygulama DB'sine çeker.

Model işleri (haftalık tahmin her Cuma 19:30 TR, aylık beklenen getiriler ayın son Cuması)
GitHub Actions'ta çalışır ve yalnızca PİYASA verisini (kişisel veri yok) ``tahmin-verisi``
dalına yayınlar:

    durum.json         {"schema": 1, "updated_at": ISO UTC, "last_job": ..., "weekly_forecast_date": ...,
                        "monthly_updated_at": ..., "counts": {...}, "db_sha256": hex, "run_url": ...}
    tahmin_verisi.db   yalnızca piyasa tabloları (tahminler, portfoy_performans, beklenen_getiriler)

Bu modül:
  1. ``durum.json``'u indirir (ETag / If-None-Match ile; değişmediyse 304 -> "guncel").
  2. ``updated_at`` yerel kayıttan yeni değilse durur ("guncel").
  3. ``tahmin_verisi.db``'yi geçici dosyaya akışla indirir (boyut sınırı), SHA-256'yı doğrular,
     ``market_data.validate_market_db`` ile içeriği denetler.
  4. Yerel DB'nin hızlı bir yedeğini alır (backups/market_sync, son N adet).
  5. ``market_data.merge_market_db`` ile yalnızca piyasa tablolarını birleştirir (kullanıcı
     tablolarına dokunulmaz).
  6. Yeni bir haftalık tahmin geldiyse liderlik tablosunu YEREL olarak hesaplar
     (kullanıcı portföyleri yalnızca burada var; Actions MPT_SKIP_LEADERBOARD=1 ile atlar).

Sonuçlar ``app_meta`` tablosuna yazılır (``market_data_*`` anahtarları) ve ``get_status()``
ile arayüze / API'ye verilir. ``sync_market_data`` hiçbir zaman istisna fırlatmaz.

Eşzamanlılık: süreç içi kilit (tek uçuş) + ``app_meta`` üzerinde zaman damgalı süreçler arası
kilit (BEGIN IMMEDIATE). Böylece birden fazla worker / CLI aynı anda birleştirme yapmaz.

Ortam değişkenleri:
  MARKET_SYNC_ENABLED            1/0 — arka plan zamanlayıcısı (testlerde varsayılan 0)
  MARKET_DATA_BASE_URL           raw dosyaların kök adresi (varsayılan: bu deponun tahmin-verisi dalı)
  MARKET_SYNC_INTERVAL_MINUTES   kontrol aralığı (varsayılan 60)
  MARKET_SYNC_TIMEOUT            HTTP zaman aşımı, saniye (varsayılan 30)
  MARKET_SYNC_MAX_MB             indirilecek DB için üst sınır (varsayılan 50)
  MARKET_SYNC_INITIAL_DELAY      açılıştan sonra ilk kontrol, saniye (varsayılan 20)
  MARKET_SYNC_BACKUP             1/0 — birleştirmeden önce yerel yedek (varsayılan 1)
  MARKET_SYNC_BACKUP_DIR         yedek klasörü (varsayılan: <DB klasörü>/backups/market_sync)
  MARKET_SYNC_BACKUP_KEEP        tutulacak senkron yedeği sayısı (varsayılan 3)
"""
import hashlib
import json
import logging
import os
import socket
import sqlite3
import tempfile
import threading
import time
import uuid
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import requests

import config
from db.schema import ensure_app_meta, get_meta, set_meta

logger = logging.getLogger("market_sync")

DEFAULT_BASE_URL = (
    "https://raw.githubusercontent.com/EnesKaraca44/bist30-portfoy-optimizasyonu/tahmin-verisi"
)
STATUS_FILE = "durum.json"
DB_FILE = "tahmin_verisi.db"
SUPPORTED_SCHEMA = 1
STALE_DAYS = 8
LOCK_TTL_SECONDS = 30 * 60
CHUNK_SIZE = 256 * 1024

# app_meta anahtarları
META_UPDATED_AT = "market_data_updated_at"
META_WEEKLY_DATE = "market_data_weekly_date"
META_MONTHLY_UPDATED_AT = "market_data_monthly_updated_at"
META_LAST_JOB = "market_data_last_job"
META_LAST_SYNC = "market_data_last_sync"        # son BAŞARILI birleştirme
META_LAST_CHECK = "market_data_last_check"      # son kontrol (sonucu ne olursa olsun)
META_LAST_RESULT = "market_data_last_result"    # son sonucun JSON özeti
META_LAST_ERROR = "market_data_last_error"      # son hata mesajı (başarıda temizlenir)
META_ETAG = "market_data_etag"
META_SHA256 = "market_data_db_sha256"
META_RUN_URL = "market_data_run_url"
META_LOCK = "market_data_sync_lock"

STATUS_UP_TO_DATE = "guncel"
STATUS_UPDATED = "guncellendi"
STATUS_DRY_RUN = "dry_run"
STATUS_BUSY = "calisiyor"
STATUS_ERROR = "hata"


class SyncError(Exception):
    """Kullanıcıya gösterilebilir (Türkçe) mesajlı senkronizasyon hatası."""


# ---------------------------------------------------------------------------
# Yapılandırma (çağrı anında okunur; testler ortamı değiştirebilir)
# ---------------------------------------------------------------------------

def _env_bool(name, default):
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() not in ("0", "false", "no", "hayir", "off")


def _env_number(name, default, cast=float, minimum=None):
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = cast(raw)
    except ValueError:
        logger.warning("Gecersiz %s=%r; varsayilan %s kullaniliyor.", name, raw, default)
        return default
    if minimum is not None and value < minimum:
        return minimum
    return value


def is_enabled():
    return _env_bool("MARKET_SYNC_ENABLED", True)


def base_url():
    return (os.environ.get("MARKET_DATA_BASE_URL") or DEFAULT_BASE_URL).rstrip("/")


def interval_minutes():
    return _env_number("MARKET_SYNC_INTERVAL_MINUTES", 60, float, minimum=1)


def timeout_seconds():
    return _env_number("MARKET_SYNC_TIMEOUT", 30, float, minimum=1)


def max_bytes():
    return int(_env_number("MARKET_SYNC_MAX_MB", 50, float, minimum=1) * 1024 * 1024)


def initial_delay_seconds():
    return _env_number("MARKET_SYNC_INITIAL_DELAY", 20, float, minimum=0)


def _db_path():
    return config.DB_PATH


# ---------------------------------------------------------------------------
# Yardımcılar
# ---------------------------------------------------------------------------

def _utcnow():
    return datetime.now(timezone.utc)


def _iso(dt):
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def parse_iso(value):
    """ISO-8601 metnini UTC'ye çevrilmiş datetime'a dönüştürür (saat dilimsizse UTC kabul)."""
    if not value or not isinstance(value, str):
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _safe_run_url(value):
    """Yalnızca GitHub https bağlantılarını kabul et (uzaktan gelen değer; javascript: vb. reddedilir)."""
    if isinstance(value, str) and value.startswith("https://github.com/") and len(value) <= 500:
        return value
    return None


_TR_TZ = timezone(timedelta(hours=3))  # Türkiye: sabit UTC+3 (yaz saati yok)


def _display_tr(value):
    """ISO zaman damgasını arayüz için 'GG.AA.YYYY SS:DD' (TR saati) biçimine çevirir."""
    dt = parse_iso(value)
    return dt.astimezone(_TR_TZ).strftime("%d.%m.%Y %H:%M") if dt else None


def _parse_date(value):
    if not value:
        return None
    try:
        return datetime.strptime(str(value)[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def _connect(timeout=30.0):
    conn = sqlite3.connect(_db_path(), timeout=timeout)
    return conn


def _read_meta(keys):
    """Verilen app_meta anahtarlarını tek bağlantıda okur. DB okunamazsa boş dict."""
    out = {k: None for k in keys}
    try:
        conn = _connect(timeout=5)
        try:
            ensure_app_meta(conn)
            for k in keys:
                out[k] = get_meta(conn, k)
        finally:
            conn.close()
    except sqlite3.Error as exc:
        logger.warning("Piyasa verisi durumu okunamadi: %s", exc)
    return out


def _write_meta(values, delete=()):
    conn = _connect()
    try:
        ensure_app_meta(conn)
        for k, v in values.items():
            if v is None:
                conn.execute("DELETE FROM app_meta WHERE key = ?", (k,))
            else:
                set_meta(conn, k, v)
        for k in delete:
            conn.execute("DELETE FROM app_meta WHERE key = ?", (k,))
        conn.commit()
    finally:
        conn.close()


def _safe_write_meta(values, delete=()):
    try:
        _write_meta(values, delete)
    except sqlite3.Error as exc:
        logger.error("Piyasa verisi durumu yazilamadi: %s", exc)


def _local_weekly_date():
    """Yerel tahminler tablosundaki en son haftalık tahmin tarihi (YYYY-MM-DD) veya None."""
    try:
        conn = _connect(timeout=5)
        try:
            row = conn.execute(
                "SELECT MAX(substr(tahmin_tarihi, 1, 10)) FROM tahminler "
                "WHERE tahmin_horizon BETWEEN 1 AND 10"
            ).fetchone()
        finally:
            conn.close()
        return row[0] if row and row[0] else None
    except sqlite3.Error:
        return None


# ---------------------------------------------------------------------------
# Süreçler arası kilit (app_meta)
# ---------------------------------------------------------------------------

_process_lock = threading.Lock()


def _new_lock_owner():
    return f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"


def _acquire_db_lock(owner):
    """app_meta'da zaman damgalı kilit alır. Başka sahibin taze kilidi varsa False."""
    conn = _connect()
    conn.isolation_level = None  # BEGIN/COMMIT'i biz yönetiyoruz
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS app_meta (key TEXT PRIMARY KEY, value TEXT)")
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute("SELECT value FROM app_meta WHERE key = ?", (META_LOCK,)).fetchone()
            if row and row[0]:
                holder, _, stamp = row[0].rpartition("|")
                started = parse_iso(stamp)
                fresh = started is not None and (_utcnow() - started).total_seconds() < LOCK_TTL_SECONDS
                if fresh and holder != owner:
                    conn.execute("ROLLBACK")
                    return False
                if not fresh:
                    logger.warning("Eski senkronizasyon kilidi devralindi: %s", row[0])
            conn.execute(
                "INSERT INTO app_meta (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (META_LOCK, f"{owner}|{_iso(_utcnow())}"),
            )
            conn.execute("COMMIT")
            return True
        except Exception:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()


def _release_db_lock(owner):
    try:
        conn = _connect()
        try:
            conn.execute(
                "DELETE FROM app_meta WHERE key = ? AND value LIKE ?",
                (META_LOCK, owner.replace("%", "") + "|%"),
            )
            conn.commit()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        logger.warning("Senkronizasyon kilidi birakilamadi: %s", exc)


# ---------------------------------------------------------------------------
# Ağ
# ---------------------------------------------------------------------------

def _fetch_status(etag=None):
    """durum.json'u indirir. (None, etag) -> 304 değişmedi; (dict, etag) -> yeni içerik."""
    url = f"{base_url()}/{STATUS_FILE}"
    headers = {"Accept": "application/json", "Cache-Control": "no-cache"}
    if etag:
        headers["If-None-Match"] = etag
    try:
        resp = requests.get(url, headers=headers, timeout=timeout_seconds())
    except requests.RequestException as exc:
        raise SyncError(f"Durum dosyasına ulaşılamadı ({type(exc).__name__}).") from exc
    try:
        if resp.status_code == 304:
            return None, etag
        if resp.status_code == 404:
            raise SyncError("Durum dosyası bulunamadı (tahmin-verisi dalı henüz yayınlanmamış olabilir).")
        if resp.status_code != 200:
            raise SyncError(f"Durum dosyası indirilemedi (HTTP {resp.status_code}).")
        try:
            data = resp.json()
        except ValueError as exc:
            raise SyncError("Durum dosyası geçerli bir JSON değil.") from exc
        return data, resp.headers.get("ETag")
    finally:
        close = getattr(resp, "close", None)
        if callable(close):
            close()


def _validate_status(data):
    if not isinstance(data, dict):
        raise SyncError("Durum dosyası beklenen biçimde değil.")
    if data.get("schema") != SUPPORTED_SCHEMA:
        raise SyncError(f"Desteklenmeyen durum şeması: {data.get('schema')!r} (beklenen {SUPPORTED_SCHEMA}).")
    if parse_iso(data.get("updated_at")) is None:
        raise SyncError("Durum dosyasında geçerli bir updated_at yok.")
    sha = data.get("db_sha256")
    if not isinstance(sha, str) or len(sha) != 64 or any(c not in "0123456789abcdefABCDEF" for c in sha):
        raise SyncError("Durum dosyasında geçerli bir db_sha256 yok.")
    wd = data.get("weekly_forecast_date")
    if wd is not None and _parse_date(wd) is None:
        raise SyncError("Durum dosyasındaki weekly_forecast_date geçersiz.")
    return data


def _download_db(dest_path, attempts=3):
    """Geçici ağ hatalarında birkaç kez yeniden dener (raw.githubusercontent bağlantıyı ara sıra koparır)."""
    try:
        delay = float(os.environ.get("MARKET_SYNC_RETRY_DELAY", "2"))
    except ValueError:
        delay = 2.0
    for attempt in range(1, attempts + 1):
        try:
            return _download_db_once(dest_path)
        except SyncError as exc:
            retryable = isinstance(exc.__cause__, requests.RequestException)
            if not retryable or attempt == attempts:
                raise
            logger.warning("İndirme denemesi %s/%s başarısız (%s); yeniden denenecek.", attempt, attempts, exc)
            time.sleep(delay * attempt)


def _download_db_once(dest_path):
    """tahmin_verisi.db'yi akışla indirir; (bayt, sha256hex) döndürür. Sınır aşılırsa SyncError."""
    url = f"{base_url()}/{DB_FILE}"
    limit = max_bytes()
    try:
        resp = requests.get(url, stream=True, timeout=timeout_seconds(), headers={"Cache-Control": "no-cache"})
    except requests.RequestException as exc:
        raise SyncError(f"Tahmin veritabanı indirilemedi ({type(exc).__name__}).") from exc
    try:
        if resp.status_code != 200:
            raise SyncError(f"Tahmin veritabanı indirilemedi (HTTP {resp.status_code}).")
        length = resp.headers.get("Content-Length")
        if length and length.isdigit() and int(length) > limit:
            raise SyncError(f"Tahmin veritabanı çok büyük ({int(length) // (1024 * 1024)} MB > sınır).")
        digest = hashlib.sha256()
        total = 0
        with open(dest_path, "wb") as fh:
            for chunk in resp.iter_content(chunk_size=CHUNK_SIZE):
                if not chunk:
                    continue
                total += len(chunk)
                if total > limit:
                    raise SyncError("Tahmin veritabanı boyut sınırını aştı; indirme durduruldu.")
                digest.update(chunk)
                fh.write(chunk)
        if total == 0:
            raise SyncError("Tahmin veritabanı boş indi.")
        return total, digest.hexdigest()
    except requests.RequestException as exc:
        raise SyncError(f"Tahmin veritabanı indirilirken bağlantı koptu ({type(exc).__name__}).") from exc
    finally:
        close = getattr(resp, "close", None)
        if callable(close):
            close()


# ---------------------------------------------------------------------------
# Yedek
# ---------------------------------------------------------------------------

def _backup_dir():
    custom = os.environ.get("MARKET_SYNC_BACKUP_DIR")
    if custom:
        return Path(custom)
    return Path(_db_path()).resolve().parent / "backups" / "market_sync"


def _backup_local_db():
    """Birleştirme öncesi yerel DB yedeği. Yedek yolunu (veya atlandıysa None) döndürür."""
    if not _env_bool("MARKET_SYNC_BACKUP", True):
        return None
    src = Path(_db_path())
    if not src.is_file():
        return None
    keep = int(_env_number("MARKET_SYNC_BACKUP_KEEP", 3, int, minimum=1))
    dest = _backup_dir()
    try:
        from scripts import backup_db
    except ImportError:
        backup_db = None
    if backup_db is not None:
        try:
            return str(backup_db.backup_database(str(src), str(dest), keep))
        except Exception as exc:
            raise SyncError(f"Senkronizasyon öncesi yedek alınamadı ({type(exc).__name__}).") from exc
    # Yedek betiği yoksa: sqlite backup API ile basit kopya
    try:
        dest.mkdir(parents=True, exist_ok=True)
        target = dest / f"{src.stem}_{datetime.now().strftime('%Y%m%d_%H%M%S')}.db"
        s = sqlite3.connect(src.resolve().as_uri() + "?mode=ro", uri=True, timeout=30)
        try:
            d = sqlite3.connect(str(target))
            try:
                s.backup(d)
            finally:
                d.close()
        finally:
            s.close()
        olds = sorted(dest.glob(f"{src.stem}_*.db"))
        for p in olds[:-keep]:
            p.unlink(missing_ok=True)
        return str(target)
    except Exception as exc:
        raise SyncError(f"Senkronizasyon öncesi yedek alınamadı ({type(exc).__name__}).") from exc


# ---------------------------------------------------------------------------
# Liderlik tablosu
# ---------------------------------------------------------------------------

def _run_leaderboard(weekly_date):
    """Yeni haftalık tahmin sonrası yerel liderlik hesabı. Hata ölümcül değildir."""
    try:
        from portfolio_vs_ai_scorer import run_leaderboard_scoring

        end_dt = None
        d = _parse_date(weekly_date)
        if d is not None:
            end_dt = datetime(d.year, d.month, d.day)
        res = run_leaderboard_scoring(end_date=end_dt) if end_dt else run_leaderboard_scoring()
        res = res or {}
        out = {
            "success": bool(res.get("success")),
            "users_scored": res.get("users_scored", 0),
            "message": res.get("message"),
        }
        logger.info("Liderlik tablosu hesaplandi: %s", out)
        return out
    except Exception as exc:
        logger.exception("Liderlik tablosu hesaplanamadi: %s", exc)
        return {"success": False, "users_scored": 0, "message": f"Liderlik tablosu hesaplanamadı ({type(exc).__name__})."}


# ---------------------------------------------------------------------------
# Ana senkronizasyon
# ---------------------------------------------------------------------------

def _result(status, message, ok=True, **extra):
    out = {"ok": ok, "status": status, "message": message}
    out.update(extra)
    return out


def _summary_for_meta(result):
    keep = ("ok", "status", "message", "updated_at", "weekly_forecast_date", "last_job",
            "merged", "counts", "leaderboard", "finished_at", "duration_s", "forced")
    return json.dumps({k: result.get(k) for k in keep if k in result}, ensure_ascii=False, default=str)


def sync_market_data(force=False, dry_run=False):
    """
    GitHub Actions'ın yayınladığı piyasa verisini yerel DB'ye çeker. Asla istisna fırlatmaz.

    force=True   : ETag / updated_at kontrolünü atlar, her durumda indirip birleştirir.
    dry_run=True : indirir + doğrular, ama yedek / birleştirme / app_meta yazımı yapmaz.

    Dönen dict: ok, status (guncel|guncellendi|dry_run|calisiyor|hata), message (Türkçe) ve
    duruma göre updated_at, weekly_forecast_date, merged, counts, leaderboard, backup ...
    """
    started = time.monotonic()
    if not _process_lock.acquire(blocking=False):
        return _result(STATUS_BUSY, "Senkronizasyon zaten çalışıyor.", ok=True)
    owner = _new_lock_owner()
    db_locked = False
    try:
        if not dry_run:
            try:
                db_locked = _acquire_db_lock(owner)
            except sqlite3.Error as exc:
                logger.error("Senkronizasyon kilidi alinamadi: %s", exc)
                return _result(STATUS_ERROR, "Yerel veritabanına erişilemedi (kilit alınamadı).", ok=False)
            if not db_locked:
                return _result(STATUS_BUSY, "Başka bir süreç senkronizasyon yapıyor.", ok=True)
        result = _sync_locked(force=force, dry_run=dry_run)
    except Exception as exc:  # beklenmeyen: asla yukarı fırlatma
        logger.exception("Piyasa verisi senkronizasyonunda beklenmeyen hata: %s", exc)
        result = _result(STATUS_ERROR, f"Beklenmeyen hata ({type(exc).__name__}).", ok=False)
    finally:
        if db_locked:
            _release_db_lock(owner)
        _process_lock.release()

    result["forced"] = bool(force)
    result["finished_at"] = _iso(_utcnow())
    result["duration_s"] = round(time.monotonic() - started, 2)
    if not dry_run and result["status"] != STATUS_BUSY:
        values = {META_LAST_CHECK: result["finished_at"], META_LAST_RESULT: _summary_for_meta(result)}
        if result["ok"]:
            values[META_LAST_ERROR] = None
        else:
            values[META_LAST_ERROR] = result["message"]
        _safe_write_meta(values)
    log = logger.info if result["ok"] else logger.warning
    log("Piyasa verisi senkronizasyonu: %s - %s", result["status"], result["message"])
    return result


def _sync_locked(force, dry_run):
    meta = _read_meta([META_ETAG, META_UPDATED_AT, META_WEEKLY_DATE, META_SHA256, META_MONTHLY_UPDATED_AT])
    try:
        data, etag = _fetch_status(None if force else meta[META_ETAG])
        if data is None:
            return _result(STATUS_UP_TO_DATE, "Tahmin verisi güncel (değişiklik yok).",
                           updated_at=meta[META_UPDATED_AT], weekly_forecast_date=meta[META_WEEKLY_DATE])
        _validate_status(data)
    except SyncError as exc:
        return _result(STATUS_ERROR, str(exc), ok=False)

    remote_updated = parse_iso(data["updated_at"])
    local_updated = parse_iso(meta[META_UPDATED_AT])
    remote_sha = data["db_sha256"].lower()
    info = {
        "updated_at": data["updated_at"],
        "weekly_forecast_date": data.get("weekly_forecast_date"),
        "last_job": data.get("last_job"),
        "run_url": _safe_run_url(data.get("run_url")),
    }

    if not force and local_updated is not None and remote_updated <= local_updated:
        if not dry_run and etag:
            _safe_write_meta({META_ETAG: etag})
        return _result(STATUS_UP_TO_DATE, "Tahmin verisi güncel.", **info)
    if not force and not dry_run and meta[META_SHA256] and meta[META_SHA256].lower() == remote_sha:
        # İçerik aynı, yalnızca zaman damgası ilerlemiş: indirmeye gerek yok
        _safe_write_meta({META_UPDATED_AT: data["updated_at"], META_ETAG: etag})
        return _result(STATUS_UP_TO_DATE, "Tahmin verisi güncel (içerik değişmemiş).", **info)

    try:
        import market_data
    except ImportError:
        return _result(STATUS_ERROR, "market_data modülü bulunamadı; birleştirme yapılamıyor.", ok=False, **info)

    tmpdir = tempfile.mkdtemp(prefix="market_sync_")
    tmp_db = os.path.join(tmpdir, DB_FILE)
    try:
        try:
            size, sha = _download_db(tmp_db)
            if sha.lower() != remote_sha:
                raise SyncError("İndirilen veritabanının SHA-256 özeti durum dosyasıyla uyuşmuyor; reddedildi.")
            try:
                counts = market_data.validate_market_db(tmp_db)
            except market_data.MarketDataError as exc:
                raise SyncError(f"Tahmin veritabanı doğrulanamadı: {exc}") from exc
        except SyncError as exc:
            return _result(STATUS_ERROR, str(exc), ok=False, **info)

        if dry_run:
            return _result(STATUS_DRY_RUN, "Deneme: veri indirildi ve doğrulandı, birleştirme yapılmadı.",
                           counts=counts, size_bytes=size,
                           would_update=force or local_updated is None or remote_updated > local_updated,
                           **info)

        prev_weekly = meta[META_WEEKLY_DATE] or _local_weekly_date()
        try:
            backup_path = _backup_local_db()
        except SyncError as exc:
            return _result(STATUS_ERROR, str(exc), ok=False, **info)
        try:
            merged = market_data.merge_market_db(tmp_db, _db_path())
        except market_data.MarketDataError as exc:
            return _result(STATUS_ERROR, f"Birleştirme reddedildi: {exc}", ok=False, backup=backup_path, **info)
        except sqlite3.Error as exc:
            logger.exception("Birlestirme sirasinda veritabani hatasi")
            return _result(STATUS_ERROR, f"Birleştirme sırasında veritabanı hatası ({type(exc).__name__}).",
                           ok=False, backup=backup_path, **info)

        now_iso = _iso(_utcnow())
        _write_meta({
            META_UPDATED_AT: data["updated_at"],
            META_WEEKLY_DATE: data.get("weekly_forecast_date") or meta[META_WEEKLY_DATE],
            META_MONTHLY_UPDATED_AT: data.get("monthly_updated_at") or meta[META_MONTHLY_UPDATED_AT],
            META_LAST_JOB: data.get("last_job"),
            META_SHA256: remote_sha,
            META_RUN_URL: info["run_url"],
            META_ETAG: etag,
            META_LAST_SYNC: now_iso,
        })

        new_weekly = data.get("weekly_forecast_date")
        leaderboard = None
        if new_weekly and new_weekly != prev_weekly:
            leaderboard = _run_leaderboard(new_weekly)

        inserted = sum(int(v.get("inserted", 0)) for v in (merged or {}).values() if isinstance(v, dict))
        updated = sum(int(v.get("updated", 0)) for v in (merged or {}).values() if isinstance(v, dict))
        msg = f"Tahmin verisi güncellendi ({inserted} yeni, {updated} güncellenen kayıt)."
        if leaderboard is not None:
            msg += " Liderlik tablosu " + ("hesaplandı." if leaderboard.get("success") else "hesaplanamadı.")
        return _result(STATUS_UPDATED, msg, merged=merged, counts=counts, backup=backup_path,
                       leaderboard=leaderboard, size_bytes=size, **info)
    finally:
        for p in (tmp_db, tmp_db + "-journal", tmp_db + "-wal", tmp_db + "-shm"):
            try:
                os.remove(p)
            except OSError:
                pass
        try:
            os.rmdir(tmpdir)
        except OSError:
            pass


# ---------------------------------------------------------------------------
# Durum (API / arayüz)
# ---------------------------------------------------------------------------

def get_status(today=None):
    """Arayüz/API için durum özeti (gizli bilgi içermez)."""
    keys = [META_LAST_SYNC, META_LAST_CHECK, META_UPDATED_AT, META_WEEKLY_DATE,
            META_MONTHLY_UPDATED_AT, META_LAST_JOB, META_LAST_ERROR, META_LAST_RESULT, META_RUN_URL]
    meta = _read_meta(keys)
    weekly = meta[META_WEEKLY_DATE]
    source = "github_actions" if weekly else None
    if not weekly:
        weekly = _local_weekly_date()
        source = "yerel" if weekly else None
    today = today or date.today()
    wd = _parse_date(weekly)
    age_days = (today - wd).days if wd else None
    last_result = None
    if meta[META_LAST_RESULT]:
        try:
            last_result = json.loads(meta[META_LAST_RESULT])
        except ValueError:
            last_result = None
    return {
        "enabled": is_enabled(),
        "last_sync": meta[META_LAST_SYNC],
        "last_check": meta[META_LAST_CHECK],
        "updated_at": meta[META_UPDATED_AT],
        "weekly_forecast_date": weekly,
        "weekly_forecast_display": wd.strftime("%d.%m.%Y") if wd else None,
        "monthly_updated_at": meta[META_MONTHLY_UPDATED_AT],
        "last_job": meta[META_LAST_JOB],
        "source": source,
        "age_days": age_days,
        "stale": age_days is None or age_days > STALE_DAYS,
        "stale_after_days": STALE_DAYS,
        "last_error": meta[META_LAST_ERROR],
        "last_result": last_result,
        "run_url": _safe_run_url(meta[META_RUN_URL]),
        "last_sync_display": _display_tr(meta[META_LAST_SYNC]),
        "last_check_display": _display_tr(meta[META_LAST_CHECK]),
        "updated_at_display": _display_tr(meta[META_UPDATED_AT]),
        "monthly_updated_display": _display_tr(meta[META_MONTHLY_UPDATED_AT]),
        "interval_minutes": interval_minutes(),
    }


# ---------------------------------------------------------------------------
# Arka plan zamanlayıcısı
# ---------------------------------------------------------------------------

_scheduler_lock = threading.Lock()
_scheduler_thread = None
_scheduler_stop = threading.Event()


def _is_reloader_parent(app=None):
    """`flask run --debug` reloader'ının üst süreci mi? (çocuk süreç WERKZEUG_RUN_MAIN=true alır)"""
    if os.environ.get("WERKZEUG_RUN_MAIN") == "true":
        return False
    if os.environ.get("FLASK_RUN_FROM_CLI") != "true":
        return False
    debug = bool(getattr(app, "debug", False)) or _env_bool("FLASK_DEBUG", False)
    return debug


def _scheduler_loop(stop_event, delay, interval):
    if stop_event.wait(delay):
        return
    while not stop_event.is_set():
        try:
            sync_market_data()
        except Exception:  # sync_market_data zaten yakalar; yine de thread ölmesin
            logger.exception("Zamanlanmis senkronizasyon hatasi")
        if stop_event.wait(interval):
            return


def start_scheduler(app=None):
    """Arka plan senkronizasyon thread'ini başlatır. Başlatıldıysa True, aksi halde False."""
    global _scheduler_thread
    if not is_enabled():
        logger.info("Piyasa verisi senkronizasyonu devre disi (MARKET_SYNC_ENABLED=0).")
        return False
    if _is_reloader_parent(app):
        return False
    with _scheduler_lock:
        if _scheduler_thread is not None and _scheduler_thread.is_alive():
            return False
        _scheduler_stop.clear()
        delay = initial_delay_seconds()
        interval = interval_minutes() * 60
        _scheduler_thread = threading.Thread(
            target=_scheduler_loop, args=(_scheduler_stop, delay, interval),
            name="market-sync", daemon=True,
        )
        _scheduler_thread.start()
    logger.info("Piyasa verisi senkronizasyonu basladi: ilk kontrol %.0f sn sonra, sonra her %.0f dk (%s).",
                delay, interval / 60, base_url())
    return True


def stop_scheduler(timeout=5):
    """Zamanlayıcıyı durdurur (testler / kapanış için)."""
    global _scheduler_thread
    with _scheduler_lock:
        thread = _scheduler_thread
        _scheduler_stop.set()
        _scheduler_thread = None
    if thread is not None:
        thread.join(timeout)


def scheduler_running():
    t = _scheduler_thread
    return t is not None and t.is_alive()


def run_in_background(force=True):
    """Senkronizasyonu ayrı thread'de başlatır; (thread, sonuç_kutusu) döndürür."""
    box = {}

    def _target():
        box["result"] = sync_market_data(force=force)

    t = threading.Thread(target=_target, name="market-sync-manual", daemon=True)
    t.start()
    return t, box
