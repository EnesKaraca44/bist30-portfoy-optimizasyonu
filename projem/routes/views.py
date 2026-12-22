"""
Geriye dönük uyumluluk katmanı.

Eskiden tüm route'lar bu dosyadaki tek bir ``register_routes(app)`` içindeydi.
Route'lar artık konu bazlı modüllerdedir ve ``routes.register_all`` tarafından
kaydedilir (bkz. routes/__init__.py):

    pages, auth_routes, pricing, portfolio, optimize, performance,
    compare, forecast_summary, macro, ipo  (+ account, admin, legal)

Bu modül route KAYDETMEZ; yalnızca eski import yollarını çalışır tutmak için
paylaşılan yardımcıları yeniden dışa aktarır.
"""
from routes._common import (  # noqa: F401
    DB_NAME,
    FORBIDDEN_ADMIN_MESSAGE,
    GENERIC_SERVER_ERROR,
    admin_required,
    logger,
    _safe_next_url,
)

__all__ = [
    "DB_NAME",
    "FORBIDDEN_ADMIN_MESSAGE",
    "GENERIC_SERVER_ERROR",
    "admin_required",
    "logger",
    "_safe_next_url",
]
