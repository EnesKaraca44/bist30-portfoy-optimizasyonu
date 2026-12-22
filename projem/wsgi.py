"""Üretim WSGI giriş noktası.

    python wsgi.py                # waitress ile servis eder (Windows + Linux)
    gunicorn wsgi:app             # Linux alternatifi (çok süreçte RATE_LIMIT_BACKEND=sqlite)

Ortam değişkenleri:
    HOST              Dinlenecek adres (varsayılan 127.0.0.1; Docker'da 0.0.0.0)
    PORT              Port (varsayılan 8000)
    WAITRESS_THREADS  İş parçacığı sayısı (varsayılan 8)
    TRUST_PROXY       Reverse proxy sayısı (ProxyFix; app.py içinde uygulanır). Ayarlıysa
                      waitress X-Forwarded-* başlıklarını silmez, ProxyFix işler.

Geliştirme için `python app.py` (Flask geliştirme sunucusu) kullanılmaya devam eder.
"""
import logging
import os

from app import app  # noqa: F401  (WSGI sunucuları `wsgi:app` olarak bulur)

application = app  # bazı WSGI sunucuları varsayılan olarak `application` arar

logger = logging.getLogger("wsgi")


def _env_int(env, name, default):
    raw = env.get(name)
    if raw is None or str(raw).strip() == "":
        return default
    try:
        return int(str(raw).strip())
    except ValueError:
        logger.warning("Gecersiz %s=%r; varsayilan %s kullaniliyor.", name, raw, default)
        return default


def server_options(environ=None):
    """waitress.serve için ayarları ortam değişkenlerinden üretir."""
    env = os.environ if environ is None else environ
    proxy = str(env.get("TRUST_PROXY") or "").strip().lower()
    behind_proxy = (proxy.isdigit() and int(proxy) > 0) or proxy in ("true", "yes", "on", "evet")
    return {
        "host": (env.get("HOST") or "127.0.0.1").strip(),
        "port": _env_int(env, "PORT", 8000),
        "threads": max(1, _env_int(env, "WAITRESS_THREADS", 8)),
        "ident": "bist30-mpt",  # Server başlığında waitress sürümünü gösterme
        # waitress 3 varsayılan olarak X-Forwarded-* başlıklarını siler. Proxy arkasında
        # bunları ProxyFix (TRUST_PROXY) işlediği için silinmemeli; proxy yoksa silinsin
        # (istemci sahte X-Forwarded-For gönderemesin).
        "clear_untrusted_proxy_headers": not behind_proxy,
    }


def main():
    from waitress import serve

    opts = server_options()
    logger.info("waitress baslatiliyor: http://%s:%s (threads=%s)", opts["host"], opts["port"], opts["threads"])
    serve(app, **opts)


if __name__ == "__main__":
    main()
