"""Merkezi loglama yapılandırması (konsol + dönen dosya).

Kullanım (app.py / wsgi.py):

    from logging_config import configure_logging
    configure_logging()

Ortam değişkenleri:
    LOG_LEVEL         DEBUG / INFO (varsayılan) / WARNING / ERROR
    LOG_DIR           Log klasörü (varsayılan: projem/logs)
    LOG_FILE          Dosya adı (varsayılan: app.log)
    LOG_MAX_BYTES     Dönme eşiği, bayt (varsayılan: 5 MB)
    LOG_BACKUP_COUNT  Saklanacak eski dosya sayısı (varsayılan: 5)
    LOG_TO_FILE       0 ise yalnızca konsola yazılır (varsayılan: 1)

Testlerde (testing_db yüklüyse) ve LOG_DIR verilmemişse dosyaya yazılmaz; böylece
test koşuları gerçek uygulama logunu kirletmez.
"""
import logging
import os
import sys
from logging.handlers import RotatingFileHandler

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_LOG_DIR = os.path.join(BASE_DIR, "logs")
LOG_FORMAT = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
DEFAULT_MAX_BYTES = 5 * 1024 * 1024
DEFAULT_BACKUP_COUNT = 5

# Bu modülün eklediği handler'ları işaretlemek için (idempotent yeniden yapılandırma)
_MARKER = "_mpt_logging_handler"


def _env_int(name, default):
    raw = os.environ.get(name)
    if raw is None or str(raw).strip() == "":
        return default
    try:
        return int(str(raw).strip())
    except ValueError:
        return default


def _env_flag(name, default=True):
    raw = os.environ.get(name)
    if raw is None or str(raw).strip() == "":
        return default
    return str(raw).strip().lower() in ("1", "true", "yes", "on", "evet")


def _parse_level(level):
    if level is None:
        level = os.environ.get("LOG_LEVEL") or "INFO"
    if isinstance(level, int):
        return level
    value = logging.getLevelName(str(level).strip().upper())
    return value if isinstance(value, int) else logging.INFO


def ensure_utf8_streams():
    """stdout/stderr UTF-8 değilse UTF-8'e (errors='replace') çevirir.

    Windows'ta çıktı bir dosyaya/boruya yönlendirildiğinde (ör. Görev Zamanlayıcı,
    .bat içinden `>> log`) Python yerel kod sayfasını (cp1254/cp857) kullanır ve Türkçe
    karakterler bozuk görünür ya da UnicodeEncodeError oluşur. reconfigure desteklemeyen
    (ör. test runner'ın değiştirdiği) akışlara dokunulmaz.
    """
    for name in ("stdout", "stderr"):
        stream = getattr(sys, name, None)
        if stream is None or not hasattr(stream, "reconfigure"):
            continue
        encoding = (getattr(stream, "encoding", "") or "").lower().replace("-", "")
        if encoding == "utf8":
            continue
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (ValueError, OSError, AttributeError):  # kapalı / özel akış
            pass


def _file_logging_wanted(log_dir):
    if log_dir is not None:
        return True
    if not _env_flag("LOG_TO_FILE", True):
        return False
    if os.environ.get("LOG_DIR"):
        return True
    # Test koşusu: açıkça istenmedikçe proje loguna yazma
    return "testing_db" not in sys.modules


def configure_logging(level=None, log_dir=None, max_bytes=None, backup_count=None,
                      log_file=None, force=False):
    """Kök logger'a konsol + RotatingFileHandler bağlar ve kök logger'ı döndürür.

    Tekrar çağrılırsa (force=False) mevcut yapılandırma korunur. force=True ise bu
    modülün daha önce eklediği handler'lar kapatılıp yeniden kurulur. Dosya
    açılamazsa (izin, salt-okunur disk) uyarı verilir ve yalnızca konsola yazılır.
    """
    root = logging.getLogger()
    ours = [h for h in root.handlers if getattr(h, _MARKER, False)]
    if ours and not force:
        return root
    for handler in ours:
        root.removeHandler(handler)
        try:
            handler.close()
        except Exception:  # pragma: no cover - kapatma hatası önemsiz
            pass

    ensure_utf8_streams()
    formatter = logging.Formatter(LOG_FORMAT)
    lvl = _parse_level(level)
    root.setLevel(lvl)

    console = logging.StreamHandler()  # sys.stderr
    console.setFormatter(formatter)
    setattr(console, _MARKER, True)
    root.addHandler(console)

    file_error = None
    if _file_logging_wanted(log_dir):
        directory = log_dir or os.environ.get("LOG_DIR") or DEFAULT_LOG_DIR
        filename = log_file or os.environ.get("LOG_FILE") or "app.log"
        mb = max_bytes if max_bytes is not None else _env_int("LOG_MAX_BYTES", DEFAULT_MAX_BYTES)
        bc = backup_count if backup_count is not None else _env_int("LOG_BACKUP_COUNT", DEFAULT_BACKUP_COUNT)
        try:
            os.makedirs(directory, exist_ok=True)
            file_handler = RotatingFileHandler(
                os.path.join(directory, filename),
                maxBytes=max(0, int(mb)),
                backupCount=max(0, int(bc)),
                encoding="utf-8",
                delay=True,
            )
            file_handler.setFormatter(formatter)
            setattr(file_handler, _MARKER, True)
            root.addHandler(file_handler)
        except OSError as exc:
            file_error = exc

    if file_error is not None:
        logging.getLogger(__name__).warning(
            "Log dosyasi acilamadi (%s); yalnizca konsola yaziliyor.", file_error)
    return root
