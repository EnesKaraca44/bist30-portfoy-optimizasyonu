"""Eski projem/mpt_veritabani.db verilerini ana DB'ye tasir (TEK SEFERLIK)."""
import os
import sqlite3
from datetime import datetime
from pathlib import Path

from config import BASE_DIR, BIST30_TICKERS, DB_PATH
from db.schema import get_meta, set_meta

LEGACY_DATA_MIGRATED_KEY = "legacy_data_migrated"


def get_legacy_db_path():
    """Legacy DB yolu; testler icin MPT_LEGACY_DB_PATH ile degistirilebilir."""
    return os.environ.get("MPT_LEGACY_DB_PATH") or os.path.join(BASE_DIR, "mpt_veritabani.db")


# Geriye donuk uyumluluk (import aninda hesaplanir; guncel deger icin get_legacy_db_path())
LEGACY_DB = get_legacy_db_path()


def connect_readonly(path):
    """Legacy DB'yi salt-okunur ac (dosyaya asla yazilmaz)."""
    return sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)


# Ticker kolonu olan tablolarda sadece guncel BIST30 hisseleri tasinir
# (eski listedeki hisseler — ör. ARCLK.IS — ana DB'ye geri eklenmesin).
TABLES_INSERT_OR_IGNORE = {
    "portfoy_performans": (
        "tahmin_tarihi, tahmin_horizon, portfoy_tahmini_getiri, portfoy_gerceklesen_getiri, "
        "portfoy_hatasi, portfoy_agirliklari, benchmark_getiri, alpha",
        "tahmin_tarihi, tahmin_horizon",
    ),
    "tahminler": (
        "ticker, tahmin_tarihi, tahmin_horizon, tahmini_getiri, gerceklesen_getiri, "
        "tahmin_hatasi, model_tipi",
        "ticker, tahmin_tarihi, tahmin_horizon",
    ),
    "duygu_analizi": (
        "ticker, duygu_skoru, algis_durumu, son_guncelleme",
        "ticker",
    ),
}


def _table_exists(conn, name):
    c = conn.cursor()
    c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name=?", (name,))
    return c.fetchone() is not None


def _copy_table(src_conn, dst_conn, table, columns, conflict_cols):
    sc = src_conn.cursor()
    dc = dst_conn.cursor()
    if not _table_exists(src_conn, table):
        return 0
    if not _table_exists(dst_conn, table):
        sc.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,))
        ddl = sc.fetchone()
        if ddl and ddl[0]:
            dc.execute(ddl[0])
    col_list = [c.strip() for c in columns.split(",")]
    placeholders = ", ".join("?" for _ in col_list)
    query = f"SELECT {columns} FROM {table}"
    params = []
    if "ticker" in col_list:
        query += f" WHERE ticker IN ({','.join('?' for _ in BIST30_TICKERS)})"
        params = list(BIST30_TICKERS)
    sc.execute(query, params)
    rows = sc.fetchall()
    inserted = 0
    for row in rows:
        try:
            dc.execute(
                f"INSERT OR IGNORE INTO {table} ({columns}) VALUES ({placeholders})",
                row,
            )
            if dc.rowcount:
                inserted += 1
        except sqlite3.OperationalError:
            # Kolon uyumsuzlugu — ortak kolonlari dene
            pass
    return inserted


def migrate_legacy_data():
    """
    Legacy DB'deki eksik kayitlari ana DB'ye kopyala.
    Sadece bir kez calisir; basari app_meta'ya 'legacy_data_migrated' olarak yazilir.
    Var olan kayitlar degistirilmez (INSERT OR IGNORE).
    """
    legacy_db = get_legacy_db_path()
    if not os.path.isfile(legacy_db):
        return
    if os.path.normcase(os.path.abspath(legacy_db)) == os.path.normcase(os.path.abspath(DB_PATH)):
        return

    try:
        dst = sqlite3.connect(DB_PATH, timeout=30.0)
        try:
            dst.execute("PRAGMA journal_mode=WAL")
            if get_meta(dst, LEGACY_DATA_MIGRATED_KEY):
                return
            src = connect_readonly(legacy_db)
            try:
                total = 0
                for table, (cols, conflict) in TABLES_INSERT_OR_IGNORE.items():
                    n = _copy_table(src, dst, table, cols, conflict)
                    if n:
                        print(f"[+] Legacy aktarim: {table} +{n} kayit")
                        total += n
            finally:
                src.close()
            set_meta(dst, LEGACY_DATA_MIGRATED_KEY, f"{datetime.now().isoformat(timespec='seconds')} inserted={total}")
            dst.commit()
            if total:
                print(f"[+] Toplam {total} legacy kayit ana DB'ye eklendi")
        finally:
            dst.close()
    except Exception as e:
        print(f"[!] Legacy veri aktarimi atlandi: {e}")
