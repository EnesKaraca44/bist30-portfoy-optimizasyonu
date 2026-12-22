"""Veritabanı şema tanımları."""
import sqlite3
from datetime import datetime

from config import DB_PATH


def get_connection(timeout=30.0):
    conn = sqlite3.connect(DB_PATH, timeout=timeout)
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def table_exists(conn, table_name):
    c = conn.cursor()
    c.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
        (table_name,),
    )
    return c.fetchone() is not None


REQUIRED_TABLES = [
    "beklenen_getiriler",
    "tahminler",
    "users",
    "user_portfolios",
]


# --- app_meta: küçük anahtar/değer tablosu (tek seferlik migrasyonlar, şema sürümleri) ---

# beklenen_getiriler tablosunun güncel şema sürümü (vade bazlı: ticker + horizon_ay)
BEKLENEN_GETIRILER_SCHEMA_VERSION = "2"
BEKLENEN_GETIRILER_SCHEMA_KEY = "schema_version.beklenen_getiriler"


def ensure_app_meta(conn):
    conn.execute(
        "CREATE TABLE IF NOT EXISTS app_meta (key TEXT PRIMARY KEY, value TEXT)"
    )


def get_meta(conn, key, default=None):
    ensure_app_meta(conn)
    row = conn.execute("SELECT value FROM app_meta WHERE key = ?", (key,)).fetchone()
    return row[0] if row else default


def set_meta(conn, key, value):
    """Değeri yazar; commit çağırana aittir."""
    ensure_app_meta(conn)
    conn.execute(
        "INSERT INTO app_meta (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, str(value)),
    )


_BEKLENEN_GETIRILER_DDL = """
    CREATE TABLE beklenen_getiriler (
        ticker TEXT NOT NULL,
        horizon_ay INTEGER NOT NULL,
        tahmini_donem_getiri REAL,
        tahmini_yillik_getiri REAL,
        tahmini_yillik_risk REAL,
        tahmini_bl_getiri REAL,
        son_guncelleme TEXT,
        PRIMARY KEY (ticker, horizon_ay)
    )
"""

_NEW_COLS = [
    "ticker", "horizon_ay", "tahmini_donem_getiri", "tahmini_yillik_getiri",
    "tahmini_yillik_risk", "tahmini_bl_getiri", "son_guncelleme",
]


def _copy_old_beklenen_getiriler(c, legacy_table, old_cols):
    """
    Eski (vadesiz) tablodaki satirlari yeni tabloya tasir.
    Eski yapi: ticker PRIMARY KEY, tahmini_yillik_getiri, son_guncelleme,
    tahmini_yillik_risk, tahmini_bl_getiri — yillik tahmin oldugu icin horizon_ay=12,
    tahmini_donem_getiri = tahmini_yillik_getiri (12 aylik donem = 1 yil).
    """
    if "ticker" not in old_cols:
        return 0
    select_parts = []
    for col in _NEW_COLS:
        if col in old_cols:
            select_parts.append(f'"{col}"')
        elif col == "horizon_ay":
            select_parts.append("12")
        elif col == "tahmini_donem_getiri" and "tahmini_yillik_getiri" in old_cols:
            select_parts.append('"tahmini_yillik_getiri"')
        else:
            select_parts.append("NULL")
    c.execute(
        f"INSERT OR IGNORE INTO beklenen_getiriler ({', '.join(_NEW_COLS)}) "
        f'SELECT {", ".join(select_parts)} FROM "{legacy_table}" WHERE ticker IS NOT NULL'
    )
    return c.rowcount if c.rowcount is not None and c.rowcount >= 0 else 0


def ensure_beklenen_getiriler_horizon_schema(conn=None):
    """
    Vade bazli (ticker, horizon_ay) tablo yapisini garanti et.

    Eski sema bulunursa tablo SILINMEZ: beklenen_getiriler_legacy_<YYYYMMDDHHMMSS>
    adiyla yeniden adlandirilir, yeni tablo olusturulur ve kopyalanabilen satirlar
    (horizon_ay=12 olarak) tasinir. Sema surumu app_meta tablosuna yazilir.
    """
    close_after = False
    if conn is None:
        conn = get_connection()
        close_after = True
    try:
        c = conn.cursor()
        exists = table_exists(conn, "beklenen_getiriler")
        if exists:
            c.execute("PRAGMA table_info(beklenen_getiriler)")
            col_names = {row[1] for row in c.fetchall()}
            if "horizon_ay" in col_names and "tahmini_donem_getiri" in col_names:
                if get_meta(conn, BEKLENEN_GETIRILER_SCHEMA_KEY) != BEKLENEN_GETIRILER_SCHEMA_VERSION:
                    set_meta(conn, BEKLENEN_GETIRILER_SCHEMA_KEY, BEKLENEN_GETIRILER_SCHEMA_VERSION)
                    conn.commit()
                return

            # Eski sema: yeniden adlandir (veri kaybi yok), yeni tabloyu olustur, satirlari kopyala
            base_name = "beklenen_getiriler_legacy_" + datetime.now().strftime("%Y%m%d%H%M%S")
            legacy_table, suffix = base_name, 1
            while table_exists(conn, legacy_table):
                legacy_table = f"{base_name}_{suffix}"
                suffix += 1
            # DDL'ler sqlite3 modulunde otomatik transaction acmaz; hepsini tek
            # transaction'da yap ki hata olursa rename geri alinsin.
            if not conn.in_transaction:
                c.execute("BEGIN")
            c.execute(f'ALTER TABLE beklenen_getiriler RENAME TO "{legacy_table}"')
            c.execute(_BEKLENEN_GETIRILER_DDL)
            copied = _copy_old_beklenen_getiriler(c, legacy_table, col_names)
            set_meta(conn, BEKLENEN_GETIRILER_SCHEMA_KEY, BEKLENEN_GETIRILER_SCHEMA_VERSION)
            conn.commit()
            print(
                f"[*] beklenen_getiriler eski semadan yukseltildi: eski tablo '{legacy_table}' "
                f"olarak saklandi, {copied} satir horizon_ay=12 ile tasindi."
            )
            return

        c.execute(_BEKLENEN_GETIRILER_DDL)
        set_meta(conn, BEKLENEN_GETIRILER_SCHEMA_KEY, BEKLENEN_GETIRILER_SCHEMA_VERSION)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        if close_after:
            conn.close()


# --- tahminler: bileşen (model bazlı) tahmin kolonları ---
#
# Sürüm 1: ensemble tahmini + yukselis_olasiligi / ham_tahmini_getiri / bias_duzeltme
# Sürüm 2: + arima_tahmini_getiri, bl_tahmini_getiri, lstm_tahmini_getiri
#          (model_selector ARIMA / LSTM / Ensemble performansını bu kolonlardan ölçer)
TAHMINLER_SCHEMA_VERSION = "2"
TAHMINLER_SCHEMA_KEY = "schema_version.tahminler"

# Bileşen tahmin kolonları (hepsi NULL olabilir; eski satırlarda NULL kalır)
TAHMINLER_COMPONENT_COLUMNS = (
    "arima_tahmini_getiri",  # ham ARIMA tahmini (BL öncesi)
    "bl_tahmini_getiri",     # Black-Litterman ile dengelenmiş ARIMA görüşü (ensemble girdisi)
    "lstm_tahmini_getiri",   # LSTM tahmini (aynı ufka çevrilmiş)
)

# Sonradan eklenen (ALTER TABLE ile tamamlanabilen) opsiyonel kolonlar, sırasıyla
TAHMINLER_OPTIONAL_COLUMNS = (
    "yukselis_olasiligi",
    "ham_tahmini_getiri",
    "bias_duzeltme",
) + TAHMINLER_COMPONENT_COLUMNS

_TAHMINLER_DDL = """
    CREATE TABLE IF NOT EXISTS tahminler (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ticker TEXT NOT NULL,
        tahmin_tarihi TEXT NOT NULL,
        tahmin_horizon INTEGER NOT NULL,
        tahmini_getiri REAL,
        gerceklesen_getiri REAL,
        tahmin_hatasi REAL,
        model_tipi TEXT,
        yukselis_olasiligi REAL,
        ham_tahmini_getiri REAL,
        bias_duzeltme REAL,
        arima_tahmini_getiri REAL,
        bl_tahmini_getiri REAL,
        lstm_tahmini_getiri REAL,
        UNIQUE(ticker, tahmin_tarihi, tahmin_horizon)
    )
"""


def table_columns(conn, table_name):
    return {row[1] for row in conn.execute(f'PRAGMA table_info("{table_name}")').fetchall()}


def ensure_tahminler_schema(conn):
    """
    tahminler tablosunu oluştur / eksik kolonları ekle (idempotent, veri kaybı yok).

    - Tablo yoksa güncel şemayla oluşturulur.
    - Varsa eksik opsiyonel kolonlar ``ALTER TABLE ... ADD COLUMN`` ile eklenir
      (mevcut satırlarda NULL kalır — eski satırlar için bileşen tahmini uydurulmaz).
    - Şema sürümü app_meta'ya (schema_version.tahminler) yazılır.
    - Başka bir süreç aynı kolonu aynı anda eklerse "duplicate column" hatası yutulur.

    Returns: eklenen kolon adlarının listesi. Commit bu fonksiyon içinde yapılır.
    """
    conn.execute(_TAHMINLER_DDL)
    existing = table_columns(conn, "tahminler")
    added = []
    for col in TAHMINLER_OPTIONAL_COLUMNS:
        if col in existing:
            continue
        try:
            conn.execute(f"ALTER TABLE tahminler ADD COLUMN {col} REAL")
            added.append(col)
        except sqlite3.OperationalError as e:
            if "duplicate column" not in str(e).lower():
                raise
    if get_meta(conn, TAHMINLER_SCHEMA_KEY) != TAHMINLER_SCHEMA_VERSION:
        set_meta(conn, TAHMINLER_SCHEMA_KEY, TAHMINLER_SCHEMA_VERSION)
    conn.commit()
    if added:
        print(f"[*] tahminler semasi yukseltildi (v{TAHMINLER_SCHEMA_VERSION}): eklenen kolonlar {', '.join(added)}")
    return added
