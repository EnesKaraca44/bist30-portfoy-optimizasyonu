"""
Piyasa (market) verisi paketleme / dogrulama / birlestirme.

GitHub Actions haftalik ve aylik model islerini kullanici verisi OLMADAN calistirir:
yalnizca piyasa tablolarini (tahminler, portfoy_performans, beklenen_getiriler)
iceren bir SQLite dosyasi (``tahmin_verisi.db``) ve bir durum dosyasi (``durum.json``)
uretir ve bunlari ``tahmin-verisi`` dalina yayinlar. Uygulama bu dosyayi indirip
``merge_market_db`` ile kendi veritabanina birlestirir (bkz. GITHUB_ACTIONS.md).

Sozlesme (uygulama tarafi market_sync.py ile ortak):
  - tahmin_verisi.db yalnizca MARKET_TABLES + market_meta (+ sqlite_sequence) icerir.
  - durum.json = {"schema": 1, "updated_at", "last_job", "weekly_forecast_date",
    "monthly_updated_at", "counts", "db_sha256", "run_url"}.
    market_meta ayni anahtarlari tasir (db_sha256 haric: dosya kendi ozetini iceremez).

Komut satiri:
    python market_data.py validate <tahmin_verisi.db> [--status <durum.json>]
"""
import hashlib
import json
import os
import sqlite3
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

MARKET_TABLES = ("tahminler", "portfoy_performans", "beklenen_getiriler")

# Kesinlikle yayinlanmamasi gereken (kisisel / uygulama ici) tablolar. Bunlarin
# disinda MARKET_TABLES ∪ ALLOWED_EXTRA_TABLES'ta olmayan her tablo da yasak sayilir.
FORBIDDEN_TABLES = (
    "users",
    "user_portfolios",
    "leaderboard",
    "subscription_events",
    "rate_limit_hits",
    "app_meta",
)
META_TABLE = "market_meta"
ALLOWED_EXTRA_TABLES = (META_TABLE, "sqlite_sequence")

# Birlestirme anahtarlari (tablolardaki UNIQUE / PRIMARY KEY kisitlariyla ayni)
UNIQUE_KEYS = {
    "tahminler": ("ticker", "tahmin_tarihi", "tahmin_horizon"),
    "portfoy_performans": ("tahmin_tarihi", "tahmin_horizon"),
    "beklenen_getiriler": ("ticker", "horizon_ay"),
}
# Kopyalanmayan / eslestirilmeyen yerel kimlik kolonlari (AUTOINCREMENT)
_LOCAL_ID_COLUMNS = {"tahminler": ("id",), "portfoy_performans": ("id",)}

MARKET_DB_FILENAME = "tahmin_verisi.db"
STATUS_FILENAME = "durum.json"
STATUS_SCHEMA_VERSION = 1
STATUS_KEYS = (
    "schema",
    "updated_at",
    "last_job",
    "weekly_forecast_date",
    "monthly_updated_at",
    "counts",
    "db_sha256",
    "run_url",
)
VALID_JOBS = ("weekly", "monthly", "weekly+monthly", "seed")

# Turkiye 2016'dan beri yil boyu UTC+3 (yaz saati yok)
_ISTANBUL_FIXED = timezone(timedelta(hours=3), "Europe/Istanbul")


class MarketDataError(Exception):
    """Piyasa verisi dosyasi gecersiz / guvensiz ya da islenemedi."""


# ---------------------------------------------------------------------------
# Tarih yardimcilari
# ---------------------------------------------------------------------------

def istanbul_tz():
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo("Europe/Istanbul")
    except Exception:  # tzdata yoksa (Windows) sabit +03:00
        return _ISTANBUL_FIXED


def istanbul_now():
    return datetime.now(istanbul_tz())


def istanbul_today():
    """Istanbul saatine gore bugunun tarihi (GitHub runner'lari UTC'dedir)."""
    return istanbul_now().date()


def is_last_friday_of_month(d):
    """d (date/datetime) ayin son Cumasi mi?"""
    if isinstance(d, datetime):
        d = d.date()
    if not isinstance(d, date):
        raise TypeError(f"date bekleniyordu: {d!r}")
    return d.weekday() == 4 and (d + timedelta(days=7)).month != d.month


def utc_now_iso():
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


# ---------------------------------------------------------------------------
# SQLite yardimcilari
# ---------------------------------------------------------------------------

def _ro_uri(path):
    return Path(path).resolve().as_uri() + "?mode=ro"


def _connect_ro(path):
    if not os.path.isfile(path):
        raise MarketDataError(f"Veritabani dosyasi bulunamadi: {path}")
    try:
        conn = sqlite3.connect(_ro_uri(path), uri=True, timeout=30.0)
        conn.execute("SELECT count(*) FROM sqlite_master").fetchone()
    except sqlite3.DatabaseError as e:
        raise MarketDataError(f"SQLite dosyasi acilamadi ({path}): {e}") from e
    return conn


def _qi(name):
    """SQL tanimlayicisini tirnakla."""
    return '"' + str(name).replace('"', '""') + '"'


def _tables(conn):
    return [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")]


def _columns(conn, table):
    return [r[1] for r in conn.execute(f"PRAGMA table_info({_qi(table)})")]


def _count(conn, table):
    return conn.execute(f"SELECT COUNT(*) FROM {_qi(table)}").fetchone()[0]


def file_sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _meta_value(value):
    if value is None:
        return None
    if isinstance(value, (dict, list, tuple)):
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    return str(value)


def _same_path(a, b):
    return os.path.normcase(os.path.realpath(os.path.abspath(a))) == os.path.normcase(
        os.path.realpath(os.path.abspath(b))
    )


# ---------------------------------------------------------------------------
# Meta bilgisi
# ---------------------------------------------------------------------------

def _monthly_iso(value):
    """beklenen_getiriler.son_guncelleme ('YYYY-MM-DD HH:MM:SS', Istanbul yerel) -> ISO."""
    if not value:
        return None
    text = str(value).strip()
    try:
        dt = datetime.fromisoformat(text.replace(" ", "T"))
    except ValueError:
        return text
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_ISTANBUL_FIXED)
    return dt.replace(microsecond=0).isoformat()


def collect_market_meta(db_path, last_job, run_url=None, updated_at=None):
    """
    DB'den durum.json / market_meta icin meta sozlugu uret (salt-okunur).
    db_sha256 burada yoktur; write_status hesaplar.
    """
    if last_job not in VALID_JOBS:
        raise ValueError(f"Gecersiz last_job: {last_job!r} (gecerli: {VALID_JOBS})")
    conn = _connect_ro(db_path)
    try:
        present = set(_tables(conn))
        counts = {t: (_count(conn, t) if t in present else 0) for t in MARKET_TABLES}
        weekly = None
        if "tahminler" in present:
            weekly = conn.execute(
                "SELECT MAX(substr(tahmin_tarihi, 1, 10)) FROM tahminler"
            ).fetchone()[0]
        monthly = None
        if "beklenen_getiriler" in present and "son_guncelleme" in _columns(conn, "beklenen_getiriler"):
            monthly = conn.execute("SELECT MAX(son_guncelleme) FROM beklenen_getiriler").fetchone()[0]
    finally:
        conn.close()
    return {
        "schema": STATUS_SCHEMA_VERSION,
        "updated_at": updated_at or utc_now_iso(),
        "last_job": last_job,
        "weekly_forecast_date": weekly,
        "monthly_updated_at": _monthly_iso(monthly),
        "counts": counts,
        "run_url": run_url,
    }


# ---------------------------------------------------------------------------
# Disa aktarma / dogrulama
# ---------------------------------------------------------------------------

def export_market_db(src_db_path, dst_db_path, meta):
    """
    src (salt-okunur acilir) DB'den YALNIZCA piyasa tablolarini iceren yeni bir
    dst dosyasi olusturur (ayni CREATE TABLE/INDEX sql'i + veriler) ve market_meta
    tablosuna meta'yi yazar. dst varsa uzerine yazilir (atomik). Satir sayilarini dondurur.
    """
    meta = dict(meta or {})
    src = _connect_ro(src_db_path)
    dst_db_path = os.fspath(dst_db_path)
    if _same_path(src_db_path, dst_db_path):
        src.close()
        raise MarketDataError("Kaynak ve hedef ayni dosya olamaz")
    os.makedirs(os.path.dirname(os.path.abspath(dst_db_path)), exist_ok=True)
    tmp_path = dst_db_path + ".tmp"
    for p in (tmp_path, tmp_path + "-journal"):
        if os.path.exists(p):
            os.remove(p)

    counts = {}
    try:
        schema_rows = {
            r[0]: r[1]
            for r in src.execute("SELECT name, sql FROM sqlite_master WHERE type='table'")
        }
        missing = [t for t in MARKET_TABLES if t not in schema_rows]
        if missing:
            raise MarketDataError(f"Kaynak DB'de piyasa tablolari eksik: {', '.join(missing)}")

        dst = sqlite3.connect(tmp_path)
        try:
            for table in MARKET_TABLES:
                dst.execute(schema_rows[table])
                for (idx_sql,) in src.execute(
                    "SELECT sql FROM sqlite_master WHERE type='index' AND tbl_name=? AND sql IS NOT NULL",
                    (table,),
                ):
                    dst.execute(idx_sql)
                cols = _columns(src, table)
                col_sql = ", ".join(_qi(c) for c in cols)
                placeholders = ", ".join("?" * len(cols))
                cur = src.execute(f"SELECT {col_sql} FROM {_qi(table)}")
                insert_sql = f"INSERT INTO {_qi(table)} ({col_sql}) VALUES ({placeholders})"
                n = 0
                while True:
                    rows = cur.fetchmany(1000)
                    if not rows:
                        break
                    dst.executemany(insert_sql, rows)
                    n += len(rows)
                counts[table] = n

            meta.setdefault("schema", STATUS_SCHEMA_VERSION)
            meta.setdefault("updated_at", utc_now_iso())
            meta["counts"] = dict(counts)
            meta.pop("db_sha256", None)  # dosya kendi ozetini iceremez
            dst.execute(f"CREATE TABLE {META_TABLE} (key TEXT PRIMARY KEY, value TEXT)")
            dst.executemany(
                f"INSERT INTO {META_TABLE} (key, value) VALUES (?, ?)",
                [(str(k), _meta_value(v)) for k, v in sorted(meta.items())],
            )
            dst.commit()
            dst.execute("VACUUM")
        finally:
            dst.close()
    except Exception:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        raise
    finally:
        src.close()

    validate_market_db(tmp_path)
    os.replace(tmp_path, dst_db_path)
    return counts


def validate_market_db(path):
    """
    Yayinlanacak / indirilen piyasa DB'sini dogrula. Satir sayilarini dondurur.
    MarketDataError: integrity_check basarisiz, piyasa tablosu eksik, ya da
    yasak/bilinmeyen tablo (veya view/trigger) var.
    """
    conn = _connect_ro(path)
    try:
        try:
            result = conn.execute("PRAGMA integrity_check").fetchall()
        except sqlite3.DatabaseError as e:
            raise MarketDataError(f"integrity_check calistirilamadi: {e}") from e
        if [r[0] for r in result] != ["ok"]:
            raise MarketDataError(f"integrity_check basarisiz: {result[:5]}")

        objects = conn.execute("SELECT type, name, tbl_name FROM sqlite_master").fetchall()
        tables = {name for typ, name, _ in objects if typ == "table"}
        allowed = set(MARKET_TABLES) | set(ALLOWED_EXTRA_TABLES)
        forbidden = sorted(t for t in tables if t in FORBIDDEN_TABLES)
        unknown = sorted(t for t in tables if t not in allowed and t not in FORBIDDEN_TABLES)
        if forbidden or unknown:
            parts = []
            if forbidden:
                parts.append(f"yasak tablolar: {', '.join(forbidden)}")
            if unknown:
                parts.append(f"bilinmeyen tablolar: {', '.join(unknown)}")
            raise MarketDataError("Piyasa DB'si izin verilmeyen tablo iceriyor (" + "; ".join(parts) + ")")
        extra_objects = sorted(
            f"{typ}:{name}" for typ, name, tbl in objects
            if typ in ("view", "trigger") or (typ == "index" and tbl not in allowed)
        )
        if extra_objects:
            raise MarketDataError(f"Piyasa DB'sinde izin verilmeyen nesneler: {', '.join(extra_objects)}")

        missing = [t for t in MARKET_TABLES if t not in tables]
        if missing:
            raise MarketDataError(f"Piyasa tablolari eksik: {', '.join(missing)}")
        for table, keys in UNIQUE_KEYS.items():
            cols = set(_columns(conn, table))
            absent = [k for k in keys if k not in cols]
            if absent:
                raise MarketDataError(f"{table} tablosunda anahtar kolonlar eksik: {', '.join(absent)}")
        return {t: _count(conn, t) for t in MARKET_TABLES}
    finally:
        conn.close()


def read_market_meta(path):
    """market_meta tablosunu sozluk olarak oku (counts JSON cozulur)."""
    conn = _connect_ro(path)
    try:
        if META_TABLE not in _tables(conn):
            return {}
        meta = dict(conn.execute(f"SELECT key, value FROM {META_TABLE}").fetchall())
    finally:
        conn.close()
    if meta.get("counts"):
        try:
            meta["counts"] = json.loads(meta["counts"])
        except (TypeError, ValueError):
            pass
    if meta.get("schema") is not None:
        try:
            meta["schema"] = int(meta["schema"])
        except (TypeError, ValueError):
            pass
    return meta


def market_content_digest(path):
    """
    Piyasa tablolarinin ICERIK ozeti (meta ve yerel id'ler haric, anahtara gore sirali).
    Iki dosyanin verisi ayni mi (ornegin "degisiklik yok, commit etme") kontrolu icin.
    """
    conn = _connect_ro(path)
    try:
        h = hashlib.sha256()
        present = set(_tables(conn))
        for table in MARKET_TABLES:
            h.update(f"#{table}\n".encode())
            if table not in present:
                continue
            skip = set(_LOCAL_ID_COLUMNS.get(table, ()))
            cols = sorted(c for c in _columns(conn, table) if c not in skip)
            order = ", ".join(_qi(k) for k in UNIQUE_KEYS[table])
            col_sql = ", ".join(_qi(c) for c in cols)
            h.update(("|".join(cols) + "\n").encode())
            for row in conn.execute(f"SELECT {col_sql} FROM {_qi(table)} ORDER BY {order}"):
                h.update((repr(row) + "\n").encode())
        return h.hexdigest()
    finally:
        conn.close()


def write_status(dst_dir, db_path, meta):
    """
    dst_dir/durum.json dosyasini yaz (atomik) ve icerigini dondur.
    counts ve db_sha256 db_path'ten hesaplanir (dosya once dogrulanir).
    """
    meta = dict(meta or {})
    counts = validate_market_db(db_path)
    last_job = meta.get("last_job")
    if last_job not in VALID_JOBS:
        raise MarketDataError(f"Gecersiz last_job: {last_job!r}")
    status = {
        "schema": STATUS_SCHEMA_VERSION,
        "updated_at": meta.get("updated_at") or utc_now_iso(),
        "last_job": last_job,
        "weekly_forecast_date": meta.get("weekly_forecast_date"),
        "monthly_updated_at": meta.get("monthly_updated_at"),
        "counts": counts,
        "db_sha256": file_sha256(db_path),
        "run_url": meta.get("run_url"),
    }
    os.makedirs(dst_dir, exist_ok=True)
    out = os.path.join(dst_dir, STATUS_FILENAME)
    tmp = out + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(status, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, out)
    return status


def verify_status(status_path, db_path):
    """durum.json ile DB tutarli mi (sha256, counts)? Sorun varsa MarketDataError."""
    with open(status_path, encoding="utf-8") as f:
        status = json.load(f)
    missing = [k for k in STATUS_KEYS if k not in status]
    if missing:
        raise MarketDataError(f"durum.json eksik anahtarlar: {', '.join(missing)}")
    if status.get("schema") != STATUS_SCHEMA_VERSION:
        raise MarketDataError(f"Desteklenmeyen durum.json semasi: {status.get('schema')!r}")
    counts = validate_market_db(db_path)
    if status["db_sha256"] != file_sha256(db_path):
        raise MarketDataError("durum.json db_sha256 degeri DB dosyasiyla uyusmuyor")
    if status["counts"] != counts:
        raise MarketDataError(f"durum.json counts uyusmuyor: {status['counts']} != {counts}")
    return status


# ---------------------------------------------------------------------------
# Birlestirme (uygulama tarafi)
# ---------------------------------------------------------------------------

def _ensure_target_schema(target_db_path):
    """Hedefte eksik piyasa tablolarini/kolonlarini uygulamanin kurulum fonksiyonlariyla olustur."""
    from db import schema
    import portfolio_performance_tracker as ppt

    conn = sqlite3.connect(target_db_path, timeout=30.0)
    try:
        schema.ensure_tahminler_schema(conn)
        schema.ensure_beklenen_getiriler_horizon_schema(conn)
    finally:
        conn.close()

    # setup_portfolio_performance_table baglanti parametresi almaz, modulun DB_NAME'ini kullanir
    if _same_path(ppt.DB_NAME, target_db_path):
        ppt.setup_portfolio_performance_table()
    else:
        original = ppt.DB_NAME
        ppt.DB_NAME = target_db_path
        try:
            ppt.setup_portfolio_performance_table()
        finally:
            ppt.DB_NAME = original


def _read_table(conn, table):
    cols = _columns(conn, table)
    rows = conn.execute(f"SELECT {', '.join(_qi(c) for c in cols)} FROM {_qi(table)}").fetchall()
    return cols, rows


def _merge_table(src_conn, tgt_conn, table, keep_target_non_null):
    keys = UNIQUE_KEYS[table]
    skip = set(_LOCAL_ID_COLUMNS.get(table, ()))
    src_cols, src_rows = _read_table(src_conn, table)
    tgt_cols = set(_columns(tgt_conn, table))
    common = [c for c in src_cols if c in tgt_cols and c not in skip]
    for k in keys:
        if k not in common:
            raise MarketDataError(f"{table}: anahtar kolon {k} iki tabloda da olmali")
    value_cols = [c for c in common if c not in keys]
    src_index = {c: i for i, c in enumerate(src_cols)}

    key_where = " AND ".join(f"{_qi(k)} = ?" for k in keys)
    select_cols = ", ".join(_qi(c) for c in keys + tuple(value_cols))
    existing = {}
    for row in tgt_conn.execute(f"SELECT {select_cols} FROM {_qi(table)}"):
        existing[tuple(row[: len(keys)])] = dict(zip(value_cols, row[len(keys):]))

    insert_sql = (
        f"INSERT INTO {_qi(table)} ({', '.join(_qi(c) for c in common)}) "
        f"VALUES ({', '.join('?' * len(common))})"
    )
    inserted = updated = 0
    for row in src_rows:
        key = tuple(row[src_index[k]] for k in keys)
        if any(v is None for v in key):
            continue
        current = existing.get(key)
        if current is None:
            tgt_conn.execute(insert_sql, [row[src_index[c]] for c in common])
            existing[key] = {c: row[src_index[c]] for c in value_cols}
            inserted += 1
            continue
        changes = {}
        for c in value_cols:
            new = row[src_index[c]]
            old = current.get(c)
            if new is None and old is not None and keep_target_non_null:
                continue
            if new != old:
                changes[c] = new
        if changes:
            set_sql = ", ".join(f"{_qi(c)} = ?" for c in changes)
            tgt_conn.execute(
                f"UPDATE {_qi(table)} SET {set_sql} WHERE {key_where}",
                list(changes.values()) + list(key),
            )
            current.update(changes)
            updated += 1
    return {"inserted": inserted, "updated": updated}


def merge_market_db(source_path, target_db_path):
    """
    Dogrulanmis piyasa DB'sini (source) uygulama DB'sine (target) birlestir.

    - tahminler / portfoy_performans: UNIQUE anahtara gore upsert; anahtar disi
      kolonlar kaynaktan guncellenir ama hedefteki NULL olmayan deger kaynaktaki
      NULL ile EZILMEZ (ornegin yerelde doldurulmus gerceklesen_getiri korunur).
    - beklenen_getiriler: PK'ye gore upsert, kaynak kazanir.
    - Yalnizca iki tabloda da olan kolonlar; yerel id'ler kopyalanmaz.
    - Tek transaction; diger tablolara dokunulmaz.

    Returns: {"tahminler": {"inserted": n, "updated": n}, ...}
    """
    validate_market_db(source_path)
    if _same_path(source_path, target_db_path):
        raise MarketDataError("Kaynak ve hedef ayni dosya olamaz")
    _ensure_target_schema(target_db_path)

    src = _connect_ro(source_path)
    tgt = sqlite3.connect(target_db_path, timeout=30.0)
    try:
        tgt.execute("BEGIN IMMEDIATE")
        result = {}
        for table in MARKET_TABLES:
            result[table] = _merge_table(
                src, tgt, table, keep_target_non_null=(table != "beklenen_getiriler")
            )
        tgt.commit()
        return result
    except Exception:
        tgt.rollback()
        raise
    finally:
        tgt.close()
        src.close()


# ---------------------------------------------------------------------------
# Komut satiri
# ---------------------------------------------------------------------------

def _main(argv=None):
    import argparse

    parser = argparse.ArgumentParser(description="Piyasa verisi (tahmin_verisi.db) araclari")
    sub = parser.add_subparsers(dest="cmd", required=True)
    v = sub.add_parser("validate", help="tahmin_verisi.db dosyasini dogrula")
    v.add_argument("db")
    v.add_argument("--status", help="durum.json (sha256/counts tutarliligi da kontrol edilir)")
    args = parser.parse_args(argv)

    try:
        if args.status:
            status = verify_status(args.status, args.db)
            print(f"[+] Dogrulandi: {args.db} + {args.status}")
            print(json.dumps(status, ensure_ascii=False, indent=2))
        else:
            counts = validate_market_db(args.db)
            print(f"[+] Dogrulandi: {args.db} {counts}")
    except (MarketDataError, OSError, ValueError) as e:
        print(f"[-] DOGRULAMA BASARISIZ: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(_main())
