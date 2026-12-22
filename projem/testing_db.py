"""
Test ortamı izolasyonu — her test dosyası proje modüllerinden ÖNCE bunu import eder:

    import testing_db  # noqa: F401

Yaptıkları (idempotent; birden çok kez import edilmesi sorun değildir):

1. Gerçek veritabanını (../mpt_veritabani.db) KORUR:
   - MPT_DB_PATH ayarlı değilse geçici bir klasör açar; gerçek DB varsa oraya
     KOPYALAR (shutil ile — sqlite ile açılmaz, böylece WAL checkpoint vb. gerçek
     dosyaya dokunmaz), yoksa uygulamanın şemasıyla boş bir DB kurar.
   - MPT_DB_PATH'i bu geçici DB'ye, MPT_LEGACY_DB_PATH'i var olmayan bir yola ayarlar
     (legacy migrasyon testte çalışmaz). Çıkışta geçici klasör silinir.
   - config bu modülden önce gerçek yolla import edilmişse yüksek sesle hata verir.
   - sqlite3.connect'i sarar: gerçek DB'ye veya legacy DB'ye (projem/mpt_veritabani.db)
     bağlantı denemesi RuntimeError ile reddedilir.
   Kaynak DB ``MPT_TEST_DB_SOURCE`` ile değiştirilebilir; var olmayan bir yol (ya da
   "none") verilirse boş-şema yolu kullanılır (CI'daki durum).

2. Ağ erişimini varsayılan olarak KAPATIR (RUN_NETWORK_TESTS=1 değilse):
   yfinance.download / yfinance.Ticker / yfinance.Tickers, requests ve urllib
   çağrıları ``NetworkBlockedError`` fırlatır. Böylece varsayılan test koşusu
   çevrimdışı, hızlı ve deterministik olur; ağa ihtiyaç duyan testler ya mock'lanır
   ya da ``requires_network`` ile işaretlenip atlanır.
"""
import atexit
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import unittest

_HERE = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(_HERE)

REAL_DB_PATH = os.path.join(PROJECT_ROOT, "mpt_veritabani.db")
LEGACY_DB_PATH = os.path.join(_HERE, "mpt_veritabani.db")

RUN_NETWORK_TESTS = os.environ.get("RUN_NETWORK_TESTS") == "1"

# GitHub Actions tahmin verisi senkronizasyon zamanlayıcısı (market_sync.py) testlerde
# varsayılan olarak KAPALI: app import edilince arka planda ağa çıkan thread başlamasın.
os.environ.setdefault("MARKET_SYNC_ENABLED", "0")
os.environ.setdefault("MARKET_SYNC_RETRY_DELAY", "0")  # testlerde yeniden deneme beklemesi yok


def _norm(path):
    return os.path.normcase(os.path.realpath(os.path.abspath(path)))


_PROTECTED = {_norm(REAL_DB_PATH), _norm(LEGACY_DB_PATH)}


def is_protected_path(path):
    """Yol gerçek/legacy DB'yi (veya onun -wal/-shm/-journal dosyalarını) gösteriyor mu?"""
    if not path:
        return False
    p = _norm(path)
    for suffix in ("-wal", "-shm", "-journal"):
        if p.endswith(suffix):
            p = p[: -len(suffix)]
    return p in _PROTECTED


class RealDatabaseAccessError(RuntimeError):
    """Test koşusu gerçek veritabanına dokunmaya çalıştı."""


class NetworkBlockedError(ConnectionError):
    """Varsayılan (çevrimdışı) test koşusunda ağ erişimi denendi."""


# Bloklanan erişim denemeleri (teşhis için; çıkışta özetlenir)
BLOCKED_DB_ATTEMPTS = []
BLOCKED_NETWORK_CALLS = []


def _is_project_module(mod):
    f = getattr(mod, "__file__", None)
    if not f:
        return False
    try:
        return os.path.commonpath([_norm(f), _norm(_HERE)]) == _norm(_HERE)
    except ValueError:  # farklı sürücüler (Windows)
        return False


def _importer_globals():
    """testing_db'yi import eden modülün globals'ı (importlib çerçeveleri atlanır)."""
    frame = sys._getframe(1)
    while frame is not None:
        name = frame.f_globals.get("__name__", "")
        if name != __name__ and not name.startswith("importlib"):
            return frame.f_globals
        frame = frame.f_back
    return {}


def _importer_already_uses_project_code(importer):
    for value in list(importer.values()):
        mod = value if isinstance(value, type(sys)) else sys.modules.get(getattr(value, "__module__", "") or "")
        if mod is not None and _is_project_module(mod) and getattr(mod, "__name__", "") != __name__:
            return True
    return False


def _assert_config_safe(importer=None):
    """
    config gerçek DB yoluyla önceden import edilmişse:
      - testing_db'yi import eden test dosyası proje kodunu ZATEN import etmişse
        (import sırası yanlış) -> RealDatabaseAccessError (yüksek sesle).
      - Aksi halde (ör. unittest discover'ın scripts/test_*.py dosyalarını önce
        yüklemesi) proje modülleri sys.modules'tan atılır, uyarı basılır ve testler
        geçici DB ile yeniden import eder. Eski referanslar sqlite3 guard'ı ile korunur.
    """
    cfg = sys.modules.get("config")
    if cfg is None:
        return
    db_path = getattr(cfg, "DB_PATH", None)
    if not (db_path and is_protected_path(db_path)):
        return
    importer_name = (importer or {}).get("__name__", "?")
    if importer and _importer_already_uses_project_code(importer):
        raise RealDatabaseAccessError(
            "config modulu testing_db'den ONCE gercek DB yoluyla import edilmis "
            f"(DB_PATH={db_path}, import eden: {importer_name}). Test dosyasinda "
            "'import testing_db' satirini tum proje importlarindan onceye tasiyin."
        )
    purged = sorted(
        name for name, mod in list(sys.modules.items())
        if mod is not None and _is_project_module(mod)
        and name != __name__
        and not name.startswith("test_")
        and not name.startswith("scripts")
    )
    for name in purged:
        del sys.modules[name]
    sys.stderr.write(
        "[testing_db] UYARI: config, testing_db'den once gercek DB yoluyla import edilmisti "
        f"(muhtemelen scripts/ altindaki test_*.py dosyalari discovery'de once yuklendi). "
        f"{len(purged)} proje modulu bosaltildi; testler gecici DB ile yeniden import edecek.\n"
    )


# ---------------------------------------------------------------------------
# 1) Veritabanı izolasyonu
# ---------------------------------------------------------------------------

def _source_db_path():
    src = os.environ.get("MPT_TEST_DB_SOURCE")
    if src is None:
        return REAL_DB_PATH
    if src.strip().lower() in ("", "none", "empty"):
        return None
    return src


def _copy_db(src, dst):
    """DB'yi dosya düzeyinde kopyala (sqlite ile açmadan). WAL içeriği de taşınır."""
    shutil.copyfile(src, dst)
    wal = src + "-wal"
    if os.path.isfile(wal) and os.path.getsize(wal) > 0:
        shutil.copyfile(wal, dst + "-wal")


def _build_empty_schema():
    """Uygulamanın tablo kurulum fonksiyonlarıyla boş şema oluştur."""
    import auth
    import performance_tracker
    import portfolio_performance_tracker
    from db import schema

    auth.setup_users_table()
    auth.setup_user_portfolios_table()
    auth.setup_leaderboard_table()
    performance_tracker.setup_performance_tables()
    portfolio_performance_tracker.setup_portfolio_performance_table()
    schema.ensure_beklenen_getiriler_horizon_schema()


def _cleanup(tmpdir):
    shutil.rmtree(tmpdir, ignore_errors=True)
    if BLOCKED_DB_ATTEMPTS:
        sys.stderr.write(
            f"\n[testing_db] UYARI: gercek DB'ye {len(BLOCKED_DB_ATTEMPTS)} baglanti denemesi "
            f"engellendi: {sorted(set(BLOCKED_DB_ATTEMPTS))}\n"
        )


TEST_DB_PATH = None
TEST_DB_MODE = None  # "copied" | "empty-schema" | "inherited"


def _setup_database(importer=None):
    global TEST_DB_PATH, TEST_DB_MODE

    existing = os.environ.get("MPT_DB_PATH")
    if existing:
        if is_protected_path(existing):
            raise RealDatabaseAccessError(
                f"MPT_DB_PATH gercek veritabanini gosteriyor ({existing}); testler bununla calismaz."
            )
        # Üst süreç (ör. run_validation veya önceki import) zaten ayarlamış
        TEST_DB_PATH = existing
        TEST_DB_MODE = os.environ.get("MPT_TEST_DB_MODE", "inherited")
        os.environ.setdefault(
            "MPT_LEGACY_DB_PATH",
            os.path.join(os.path.dirname(existing), "legacy_yok.db"),
        )
        _assert_config_safe(importer)
        return

    _assert_config_safe(importer)

    tmpdir = tempfile.mkdtemp(prefix="mpt_test_")
    atexit.register(_cleanup, tmpdir)
    db_path = os.path.join(tmpdir, "mpt_test.db")

    src = _source_db_path()
    copied = False
    if src and os.path.isfile(src):
        _copy_db(src, db_path)
        copied = True

    os.environ["MPT_DB_PATH"] = db_path
    # Legacy migrasyon (projem/mpt_veritabani.db -> ana DB) testte atlanır
    os.environ["MPT_LEGACY_DB_PATH"] = os.path.join(tmpdir, "legacy_yok.db")
    TEST_DB_MODE = "copied" if copied else "empty-schema"
    os.environ["MPT_TEST_DB_MODE"] = TEST_DB_MODE
    TEST_DB_PATH = db_path

    if not copied:
        _build_empty_schema()


_original_connect = getattr(sqlite3.connect, "_mpt_original", sqlite3.connect)


def _guarded_connect(database, *args, **kwargs):
    target = database
    if isinstance(target, bytes):
        target = os.fsdecode(target)
    elif isinstance(target, os.PathLike):
        target = os.fspath(target)
    if isinstance(target, str) and target and target != ":memory:":
        path = target
        if path.startswith("file:"):
            # file:relative, file:/abs, file:///C:/abs, file://localhost/abs ve %-kodlu yollar
            from urllib.parse import unquote
            path = unquote(path[5:].split("?", 1)[0].split("#", 1)[0])
            if path.startswith("//"):
                path = path[2:]
                if path.lower().startswith("localhost/"):
                    path = path[len("localhost"):]
            if re.match(r"^/+[A-Za-z]:[/\\]", path):
                path = path.lstrip("/")
        if path and path != ":memory:" and is_protected_path(path):
            BLOCKED_DB_ATTEMPTS.append(path)
            raise RealDatabaseAccessError(
                f"Test kosusu gercek veritabanina baglanmaya calisti: {path}"
            )
    return _original_connect(database, *args, **kwargs)


_guarded_connect._mpt_original = _original_connect


# ---------------------------------------------------------------------------
# 2) Ağ izolasyonu
# ---------------------------------------------------------------------------

def _blocked(name):
    def _raise(*args, **kwargs):
        BLOCKED_NETWORK_CALLS.append(name)
        raise NetworkBlockedError(
            f"Cevrimdisi test kosusunda ag cagrisi engellendi: {name}. "
            "Testi mock'layin veya RUN_NETWORK_TESTS=1 ile calistirin."
        )

    _raise._mpt_blocked = True
    return _raise


def _install_network_guard():
    try:
        import yfinance
    except ImportError:
        yfinance = None
    if yfinance is not None and not getattr(yfinance.download, "_mpt_blocked", False):
        yfinance.download = _blocked("yfinance.download")
        yfinance.Ticker = _blocked("yfinance.Ticker")
        yfinance.Tickers = _blocked("yfinance.Tickers")

    try:
        import requests
    except ImportError:
        requests = None
    if requests is not None and not getattr(requests.Session.request, "_mpt_blocked", False):
        requests.Session.request = _blocked("requests")
        # requests.get vb. Session.request'e gider; doğrudan api fonksiyonlarını da kapat
        for fn in ("get", "post", "put", "delete", "head", "patch", "request"):
            setattr(requests, fn, _blocked(f"requests.{fn}"))
        requests.api.request = _blocked("requests.api.request")

    import urllib.request

    if not getattr(urllib.request.urlopen, "_mpt_blocked", False):
        urllib.request.urlopen = _blocked("urllib.request.urlopen")


def requires_network(obj):
    """Ağa ihtiyaç duyan test/sınıf için dekoratör (RUN_NETWORK_TESTS=1 olmadıkça atlanır)."""
    return unittest.skipUnless(
        RUN_NETWORK_TESTS, "Ag gerektirir (calistirmak icin RUN_NETWORK_TESTS=1)"
    )(obj)


def tensorflow_available():
    try:
        import importlib.util

        return importlib.util.find_spec("tensorflow") is not None
    except (ImportError, ValueError):
        return False


requires_tensorflow = unittest.skipUnless(tensorflow_available(), "TensorFlow kurulu degil")


def import_app():
    """
    Flask uygulamasını, açılıştaki arka plan backfill thread'i (yfinance) devre dışı
    bırakılmış şekilde import eder ve döndürür.
    """
    if "app" in sys.modules:
        return sys.modules["app"].app
    from unittest.mock import patch

    import portfolio_performance_tracker

    with patch.object(portfolio_performance_tracker, "backfill_portfolio_performance", lambda *a, **k: 0):
        import app as app_module
    return app_module.app


def fake_yf_download(seed=0, drift=0.0005, vol=0.015):
    """
    yfinance.download yerine kullanılacak deterministik sahte fonksiyon döndürür.
    Dönen DataFrame yfinance gibi (alan, ticker) MultiIndex kolonludur; tarih aralığı
    start/end (veya period='5d' gibi) parametrelerinden türetilir.

        with patch("portfolio.optimizer.yf.download", side_effect=testing_db.fake_yf_download()):
            ...
    """
    import zlib

    import numpy as np
    import pandas as pd

    def _download(tickers, start=None, end=None, period=None, **kwargs):
        if isinstance(tickers, str):
            tickers = tickers.replace(",", " ").split()
        tickers = list(tickers)
        end_ts = pd.Timestamp(end) if end is not None else pd.Timestamp.today().normalize()
        if start is not None:
            idx = pd.bdate_range(pd.Timestamp(start), end_ts - pd.Timedelta(days=1))
        else:
            n = 5
            if period and str(period).endswith("d"):
                n = int(str(period)[:-1])
            elif period and str(period).endswith("mo"):
                n = int(str(period)[:-2]) * 21
            elif period and str(period).endswith("y"):
                n = int(str(period)[:-1]) * 252
            idx = pd.bdate_range(end=end_ts - pd.Timedelta(days=1), periods=n)
        frames = {}
        for t in tickers:
            rng = np.random.default_rng(seed + zlib.crc32(t.encode("utf-8")))
            close = 100 * np.cumprod(1 + rng.normal(drift, vol, len(idx)))
            frames[("Close", t)] = close
            frames[("Open", t)] = close * (1 - 0.002)
            frames[("High", t)] = close * 1.01
            frames[("Low", t)] = close * 0.99
            frames[("Volume", t)] = rng.integers(1_000_000, 5_000_000, len(idx)).astype(float)
        df = pd.DataFrame(frames, index=idx)
        df.columns = pd.MultiIndex.from_tuples(df.columns, names=["Price", "Ticker"])
        df.index.name = "Date"
        return df

    return _download


def login_test_user(client, email="test-kullanici@example.com", password="test-parola-123"):
    """
    Geçici DB'de (yoksa) bir test kullanıcısı oluşturur ve test client oturumuna
    Flask-Login üzerinden giriş yapmış olarak yazar. Kullanıcıyı döndürür.
    """
    from auth import User

    user = User.get_by_email(email) or User.create(email, password)
    if user is None:
        raise RuntimeError(f"Test kullanicisi olusturulamadi: {email}")
    with client.session_transaction() as sess:
        sess["_user_id"] = user.get_id()
        sess["_fresh"] = True
    return user


def csrf_headers(client):
    """Oturuma bir CSRF token'ı yazar ve isteklerde gönderilecek header'ı döndürür."""
    import secrets

    try:
        from security import CSRF_HEADER, CSRF_SESSION_KEY
    except ImportError:  # güvenlik modülü yoksa CSRF de yoktur
        return {}
    with client.session_transaction() as sess:
        token = sess.get(CSRF_SESSION_KEY)
        if not token:
            token = secrets.token_urlsafe(32)
            sess[CSRF_SESSION_KEY] = token
    return {CSRF_HEADER: token}


# ---------------------------------------------------------------------------
# Modül yüklenince çalışır (idempotent)
# ---------------------------------------------------------------------------

if not getattr(sys.modules[__name__], "_MPT_INITIALIZED", False):
    sqlite3.connect = _guarded_connect
    if not RUN_NETWORK_TESTS:
        _install_network_guard()
    _setup_database(_importer_globals())
    if not RUN_NETWORK_TESTS:
        # Ağ kapalıyken makro indirme denemeleri arasında 5 sn beklenmesin
        # (3 sembol x 5 sn = her ARIMA/makro çağrısında 15 sn kayıp).
        import macro_features as _macro_features

        _macro_features.DOWNLOAD_RETRY_DELAY = 0
    _MPT_INITIALIZED = True
