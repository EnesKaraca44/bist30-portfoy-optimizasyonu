"""Yerel veritabanindan yayinlanabilir piyasa verisi paketi (seed) uretir.

    python scripts/export_market_data.py --src ../mpt_veritabani.db --out ../_tahmin_seed --job seed

Kaynak DB SALT-OKUNUR acilir (hicbir sey yazilmaz). --out klasorune:
  - tahmin_verisi.db : yalnizca tahminler, portfoy_performans, beklenen_getiriler + market_meta
                       (users, user_portfolios, leaderboard vb. KISISEL tablolar kopyalanmaz)
  - durum.json       : sha256, satir sayilari, haftalik tahmin tarihi vb.
yazilir. Bu iki dosya GitHub'daki ``tahmin-verisi`` dalina konur (bkz. GITHUB_ACTIONS.md).

Cikis kodlari: 0 basarili, 1 disa aktarma/dogrulama hatasi, 2 kaynak DB yok.
"""
import argparse
import os
import sys

try:  # projem/ kokunu sys.path'e ekler (dogrudan calistirma veya 'from scripts import ...')
    import scripts._bootstrap  # noqa: F401
except ImportError:
    import _bootstrap  # noqa: F401

import market_data as md


def main(argv=None):
    parser = argparse.ArgumentParser(description="Piyasa verisi (tahmin_verisi.db + durum.json) uret")
    parser.add_argument("--src", required=True, help="Kaynak SQLite DB (salt-okunur acilir)")
    parser.add_argument("--out", required=True, help="Cikti klasoru")
    parser.add_argument("--job", default="seed", choices=md.VALID_JOBS, help="durum.json last_job degeri")
    parser.add_argument("--run-url", default=None)
    args = parser.parse_args(argv)

    src = os.path.abspath(args.src)
    if not os.path.isfile(src):
        print(f"[-] Kaynak DB bulunamadi: {src}", file=sys.stderr)
        return 2
    out_dir = os.path.abspath(args.out)
    out_db = os.path.join(out_dir, md.MARKET_DB_FILENAME)
    try:
        meta = md.collect_market_meta(src, args.job, run_url=args.run_url)
        counts = md.export_market_db(src, out_db, meta)
        status = md.write_status(out_dir, out_db, meta)
        md.verify_status(os.path.join(out_dir, md.STATUS_FILENAME), out_db)
    except (md.MarketDataError, OSError, ValueError) as e:
        print(f"[-] Disa aktarma basarisiz: {e}", file=sys.stderr)
        return 1

    print(f"[+] {out_db}")
    print(f"[+] {os.path.join(out_dir, md.STATUS_FILENAME)}")
    print(f"    satirlar: {counts}")
    print(f"    haftalik tahmin tarihi: {status['weekly_forecast_date']} | "
          f"aylik guncelleme: {status['monthly_updated_at']}")
    print(f"    sha256: {status['db_sha256']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
