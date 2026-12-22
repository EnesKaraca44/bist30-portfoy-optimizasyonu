"""GitHub Actions'ın yayınladığı tahmin verisini (tahmin-verisi dalı) yerel DB'ye çeker.

    python scripts/sync_market_data.py              # yeni veri varsa indir + birleştir
    python scripts/sync_market_data.py --force      # ETag / updated_at kontrolü olmadan zorla
    python scripts/sync_market_data.py --dry-run    # indir + doğrula, DB'ye yazma
    python scripts/sync_market_data.py --status     # yalnızca yerel durumu göster
    python scripts/sync_market_data.py --json       # sonucu JSON olarak yaz

Uygulama çalışırken de güvenle kullanılabilir (süreçler arası kilit). Ortam değişkenleri
için bkz. market_sync.py (MARKET_DATA_BASE_URL, MARKET_SYNC_TIMEOUT ...). projem/.env okunur.

Çıkış kodları: 0 başarılı / güncel / deneme, 1 hata, 2 başka bir süreç senkronize ediyor.
"""
import argparse
import json
import logging
import sys

try:
    import _bootstrap  # noqa: F401  (doğrudan çalıştırma: projem/ kökünü sys.path'e ekler)
except ImportError:  # paket olarak import edildiğinde (scripts.sync_market_data)
    from scripts import _bootstrap  # noqa: F401

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_BUSY = 2


def build_parser():
    p = argparse.ArgumentParser(description="GitHub Actions tahmin verisini yerel veritabanina senkronize et.")
    p.add_argument("--force", action="store_true", help="Guncel gorunse bile indir ve birlestir")
    p.add_argument("--dry-run", action="store_true", help="Indir ve dogrula; veritabanina yazma")
    p.add_argument("--status", action="store_true", help="Yalnizca yerel senkronizasyon durumunu goster")
    p.add_argument("--json", action="store_true", help="Sonucu JSON olarak yaz")
    p.add_argument("--quiet", action="store_true", help="Yalnizca hatalari yaz")
    return p


def _print(obj, as_json):
    if as_json:
        print(json.dumps(obj, ensure_ascii=False, indent=2, default=str))
        return
    if "status" in obj and "message" in obj:
        print(f"[{obj['status']}] {obj['message']}")
        for key in ("updated_at", "weekly_forecast_date", "last_job", "counts", "merged", "leaderboard", "backup"):
            if obj.get(key) is not None:
                print(f"  {key}: {obj[key]}")
    else:
        for key, value in obj.items():
            print(f"  {key}: {value}")


def main(argv=None):
    args = build_parser().parse_args(argv)
    if not logging.getLogger().handlers:
        logging.basicConfig(level=logging.WARNING if args.quiet else logging.INFO,
                            format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    import market_sync

    if args.status:
        _print(market_sync.get_status(), args.json)
        return EXIT_OK

    result = market_sync.sync_market_data(force=args.force, dry_run=args.dry_run)
    if not args.quiet or not result.get("ok"):
        _print(result, args.json)
    if result.get("status") == market_sync.STATUS_BUSY:
        return EXIT_BUSY
    return EXIT_OK if result.get("ok") else EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
