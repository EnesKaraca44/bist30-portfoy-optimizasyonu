"""
config.BIST30_TICKERS listesinde artik olmayan hisselere (ör. ARCLK.IS) ait eski kayitlari
listeler ve istenirse siler.

Kullanim (projem/ klasorunden):
    python scripts/cleanup_stale_tickers.py            # DRY-RUN: sadece sayilari gosterir (DB salt-okunur acilir)
    python scripts/cleanup_stale_tickers.py --apply    # once zaman damgali yedek alir, sonra siler
    python scripts/cleanup_stale_tickers.py --db C:/yol/baska.db

Notlar:
- 'ticker' kolonu olan tum tablolar taranir; *_legacy_* arsiv tablolarina dokunulmaz.
- portfoy_performans.portfoy_agirliklari (JSON) icindeki eski hisseler sadece RAPORLANIR,
  gecmis portfoy kayitlari silinmez.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # "python scripts/x.py" ile de calissin
import scripts._bootstrap  # noqa: F401

import argparse
import json
import sqlite3
from datetime import datetime

from config import BIST30_TICKERS, DB_PATH


def _connect(db_path, readonly):
    if readonly:
        return sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True)
    return sqlite3.connect(db_path, timeout=30.0)


def _ticker_tables(conn):
    tables = []
    for (name,) in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
    ):
        if "_legacy_" in name:
            continue
        cols = {r[1] for r in conn.execute(f'PRAGMA table_info("{name}")')}
        if "ticker" in cols:
            tables.append(name)
    return tables


def find_stale(conn, valid):
    """{tablo: [(ticker, adet), ...]} dondurur."""
    placeholders = ",".join("?" for _ in valid)
    result = {}
    for table in _ticker_tables(conn):
        rows = conn.execute(
            f'SELECT ticker, COUNT(*) FROM "{table}" '
            f"WHERE ticker IS NULL OR ticker NOT IN ({placeholders}) "
            f"GROUP BY ticker ORDER BY COUNT(*) DESC, ticker",
            list(valid),
        ).fetchall()
        result[table] = rows
    return result


def stale_in_portfolio_weights(conn, valid):
    """portfoy_performans agirlik JSON'larinda gecen eski hisseler: {ticker: satir_sayisi}."""
    out = {}
    try:
        rows = conn.execute("SELECT portfoy_agirliklari FROM portfoy_performans").fetchall()
    except sqlite3.OperationalError:
        return out
    for (raw,) in rows:
        try:
            weights = json.loads(raw) if raw else {}
        except (TypeError, ValueError):
            continue
        if not isinstance(weights, dict):
            continue
        for t in weights:
            if t not in valid:
                out[t] = out.get(t, 0) + 1
    return out


def backup_db(db_path):
    src = Path(db_path).resolve()
    dest = src.with_name(f"{src.stem}.backup_{datetime.now().strftime('%Y%m%d_%H%M%S')}{src.suffix}")
    s = sqlite3.connect(str(src), timeout=30.0)
    d = sqlite3.connect(str(dest))
    try:
        s.backup(d)  # WAL icerigi dahil tutarli kopya
    finally:
        d.close()
        s.close()
    return dest


def main(argv=None):
    ap = argparse.ArgumentParser(description="BIST30 listesinde olmayan hisselerin kayitlarini temizle")
    ap.add_argument("--db", default=DB_PATH, help=f"Veritabani yolu (varsayilan: {DB_PATH})")
    ap.add_argument("--apply", action="store_true", help="Gercekten sil (once yedek alinir)")
    args = ap.parse_args(argv)

    db_path = args.db
    if not Path(db_path).is_file():
        print(f"[-] Veritabani bulunamadi: {db_path}")
        return 1

    valid = list(BIST30_TICKERS)
    mode = "APPLY" if args.apply else "DRY-RUN (salt-okunur)"
    print(f"[*] DB: {Path(db_path).resolve()}")
    print(f"[*] Mod: {mode}  |  Gecerli hisse sayisi: {len(valid)}")

    conn = _connect(db_path, readonly=not args.apply)
    try:
        stale = find_stale(conn, valid)
        total = 0
        print("\n--- Eski (listede olmayan) hisse kayitlari ---")
        for table, rows in stale.items():
            n = sum(c for _, c in rows)
            total += n
            print(f"{table}: {n} satir")
            for ticker, cnt in rows:
                print(f"    {ticker}: {cnt}")
        print(f"TOPLAM: {total} satir")

        weights = stale_in_portfolio_weights(conn, valid)
        if weights:
            print("\n--- portfoy_performans agirliklarinda gecen eski hisseler (sadece bilgi, silinmez) ---")
            for t, cnt in sorted(weights.items(), key=lambda x: (-x[1], x[0])):
                print(f"    {t}: {cnt} portfoy kaydi")

        if not args.apply:
            print("\n[i] Dry-run: hicbir sey silinmedi. Silmek icin --apply kullanin.")
            return 0
        if total == 0:
            print("\n[i] Silinecek kayit yok.")
            return 0
    finally:
        conn.close()

    dest = backup_db(db_path)
    print(f"\n[+] Yedek alindi: {dest}")

    conn = _connect(db_path, readonly=False)
    try:
        placeholders = ",".join("?" for _ in valid)
        deleted = 0
        for table, rows in stale.items():
            if not rows:
                continue
            cur = conn.execute(
                f'DELETE FROM "{table}" WHERE ticker IS NULL OR ticker NOT IN ({placeholders})',
                valid,
            )
            print(f"[-] {table}: {cur.rowcount} satir silindi")
            deleted += cur.rowcount
        conn.commit()
        print(f"[+] Toplam {deleted} satir silindi.")
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
