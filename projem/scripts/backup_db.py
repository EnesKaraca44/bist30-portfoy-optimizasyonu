"""SQLite veritabanının çevrimiçi (uygulama çalışırken) yedeğini alır.

    python scripts/backup_db.py                  # varsayılan DB -> backups/
    python scripts/backup_db.py --keep 30        # son 30 yedeği tut
    python scripts/backup_db.py --db yol.db --dest D:/yedek

Adımlar:
  1. Kaynak DB salt-okunur (mode=ro) açılır; sqlite backup API ile tutarlı bir anlık
     görüntü ``<dest>/<ad>_YYYYMMDD_HHMMSS.db.partial`` dosyasına kopyalanır
     (uygulama yazmaya devam edebilir; WAL içeriği de dahildir).
  2. Kopya tek dosyalık (journal_mode=DELETE) hale getirilir ve ``PRAGMA integrity_check``
     ile doğrulanır; başarılıysa ``.db`` adına taşınır, değilse silinir.
  3. Saklama: aynı ada sahip en yeni N yedek tutulur, eskileri silinir.

Ortam değişkenleri: MPT_DB_PATH (kaynak), BACKUP_DIR (hedef, varsayılan <proje kökü>/backups),
BACKUP_KEEP (varsayılan 14; 0 = hepsini tut). projem/.env de okunur.

Çıkış kodları: 0 başarılı, 1 beklenmeyen hata, 2 kaynak DB yok, 3 bütünlük kontrolü başarısız.

Geri yükleme (bkz. DEPLOY.md): uygulamayı durdurun, yedeği mpt_veritabani.db adıyla
kopyalayın, eski -wal/-shm dosyalarını silin, uygulamayı başlatın.
"""
import argparse
import logging
import os
import re
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

PROJEM_DIR = Path(__file__).resolve().parent.parent
PROJECT_ROOT = PROJEM_DIR.parent
DEFAULT_DB_PATH = PROJECT_ROOT / "mpt_veritabani.db"  # config.DB_PATH ile aynı varsayılan
DEFAULT_BACKUP_DIR = PROJECT_ROOT / "backups"
DEFAULT_KEEP = 14

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_SOURCE_MISSING = 2
EXIT_INTEGRITY_FAILED = 3

TIMESTAMP_FORMAT = "%Y%m%d_%H%M%S"

logger = logging.getLogger("backup_db")


class BackupError(Exception):
    exit_code = EXIT_ERROR


class SourceMissingError(BackupError):
    exit_code = EXIT_SOURCE_MISSING


class IntegrityCheckError(BackupError):
    exit_code = EXIT_INTEGRITY_FAILED


def _load_dotenv():
    try:
        from dotenv import load_dotenv
    except ImportError:
        return
    load_dotenv(PROJEM_DIR / ".env")


def default_db_path():
    return Path(os.environ.get("MPT_DB_PATH") or DEFAULT_DB_PATH)


def default_backup_dir():
    return Path(os.environ.get("BACKUP_DIR") or DEFAULT_BACKUP_DIR)


def default_keep():
    raw = os.environ.get("BACKUP_KEEP")
    try:
        return int(raw) if raw not in (None, "") else DEFAULT_KEEP
    except ValueError:
        logger.warning("Gecersiz BACKUP_KEEP=%r; %s kullaniliyor.", raw, DEFAULT_KEEP)
        return DEFAULT_KEEP


def _backup_pattern(stem):
    return re.compile(r"^" + re.escape(stem) + r"_(\d{8}_\d{6})(?:_(\d+))?\.db$")


def list_backups(dest_dir, stem):
    """Bu ada ait yedekleri eskiden yeniye sıralı döndürür."""
    dest_dir = Path(dest_dir)
    if not dest_dir.is_dir():
        return []
    pattern = _backup_pattern(stem)
    found = []
    for entry in dest_dir.iterdir():
        m = pattern.match(entry.name)
        if m and entry.is_file():
            found.append(((m.group(1), int(m.group(2) or 0)), entry))
    found.sort(key=lambda item: item[0])
    return [path for _, path in found]


def prune_backups(dest_dir, stem, keep):
    """En yeni ``keep`` yedek dışındakileri siler; silinen yolları döndürür. keep<=0: silme."""
    if keep is None or keep <= 0:
        return []
    backups = list_backups(dest_dir, stem)
    removed = []
    for path in backups[:-keep] if len(backups) > keep else []:
        try:
            path.unlink()
            removed.append(path)
        except OSError as exc:
            logger.warning("Eski yedek silinemedi: %s (%s)", path, exc)
    return removed


def integrity_check(db_path):
    """``PRAGMA integrity_check`` sonucunu döndürür ('ok' = sağlam)."""
    conn = sqlite3.connect(str(db_path))
    try:
        rows = conn.execute("PRAGMA integrity_check").fetchall()
    finally:
        conn.close()
    return "; ".join(str(r[0]) for r in rows) if rows else "bos sonuc"


def _target_path(dest_dir, stem, now):
    """Yeni yedeğin adı. Aynı saniyede birden fazla yedek alınırsa ``_1``, ``_2`` ... eklenir;
    sonek, o saniyeye ait mevcut en büyük sonekten büyük seçilir (silinmiş bir adı yeniden
    kullanıp sıralamayı bozmamak için)."""
    ts = now.strftime(TIMESTAMP_FORMAT)
    pattern = _backup_pattern(stem)
    used = [-1]
    for entry in dest_dir.iterdir():
        name = entry.name[:-len(".partial")] if entry.name.endswith(".partial") else entry.name
        m = pattern.match(name)
        if m and m.group(1) == ts:
            used.append(int(m.group(2) or 0))
    n = max(used) + 1
    return dest_dir / (f"{stem}_{ts}.db" if n == 0 else f"{stem}_{ts}_{n}.db")


def _remove_quietly(path):
    for p in (path, Path(str(path) + "-journal"), Path(str(path) + "-wal"), Path(str(path) + "-shm")):
        try:
            p.unlink()
        except FileNotFoundError:
            pass
        except OSError as exc:
            logger.warning("Gecici dosya silinemedi: %s (%s)", p, exc)


def backup_database(db_path=None, dest_dir=None, keep=None, now=None):
    """Yedek alır, doğrular, saklama politikasını uygular; yedeğin yolunu döndürür."""
    src = Path(db_path) if db_path else default_db_path()
    dest = Path(dest_dir) if dest_dir else default_backup_dir()
    keep = default_keep() if keep is None else int(keep)
    now = now or datetime.now()

    if not src.is_file():
        raise SourceMissingError(f"Kaynak veritabani bulunamadi: {src}")
    dest.mkdir(parents=True, exist_ok=True)

    target = _target_path(dest, src.stem, now)
    partial = target.with_name(target.name + ".partial")

    # Kaynağı salt-okunur aç: yedekleme kaynağa asla yazmaz
    src_conn = sqlite3.connect(src.resolve().as_uri() + "?mode=ro", uri=True, timeout=30)
    try:
        dst_conn = sqlite3.connect(str(partial))
        try:
            src_conn.backup(dst_conn, pages=1024)
            # Kopya tek başına taşınabilir olsun (-wal/-shm gerektirmesin)
            dst_conn.execute("PRAGMA journal_mode=DELETE").fetchone()
            dst_conn.commit()
        finally:
            dst_conn.close()
    except Exception:
        _remove_quietly(partial)
        raise
    finally:
        src_conn.close()

    try:
        result = integrity_check(partial)
    except sqlite3.Error as exc:
        result = f"kontrol calistirilamadi: {exc}"
    if result != "ok":
        _remove_quietly(partial)
        raise IntegrityCheckError(f"Yedek butunluk kontrolunden gecemedi ({result}); yedek silindi.")

    os.replace(partial, target)
    size_kb = target.stat().st_size / 1024
    removed = prune_backups(dest, src.stem, keep)
    logger.info("Yedek alindi: %s (%.1f KB)%s", target, size_kb,
                f"; {len(removed)} eski yedek silindi" if removed else "")
    return target


def build_parser():
    p = argparse.ArgumentParser(description="SQLite veritabani yedegi (cevrimici, dogrulamali).")
    p.add_argument("--db", help="Kaynak DB (varsayilan: MPT_DB_PATH veya <proje>/mpt_veritabani.db)")
    p.add_argument("--dest", help="Hedef klasor (varsayilan: BACKUP_DIR veya <proje>/backups)")
    p.add_argument("--keep", type=int, help="Tutulacak yedek sayisi (varsayilan: BACKUP_KEEP veya 14; 0=hepsi)")
    p.add_argument("--quiet", action="store_true", help="Yalnizca hatalari yaz")
    return p


def main(argv=None):
    args = build_parser().parse_args(argv)
    if not logging.getLogger().handlers:
        logging.basicConfig(level=logging.WARNING if args.quiet else logging.INFO,
                            format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    _load_dotenv()
    try:
        path = backup_database(args.db, args.dest, args.keep)
    except BackupError as exc:
        logger.error("%s", exc)
        return exc.exit_code
    except Exception as exc:  # sqlite3.Error, OSError ...
        logger.error("Yedekleme basarisiz: %s", exc)
        return EXIT_ERROR
    if not args.quiet:
        print(path)
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
