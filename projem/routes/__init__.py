"""
Flask route kayıtları.

Her modül ``register_routes(app)`` sunar ve route'ları doğrudan ``app`` üzerine
kaydeder (Blueprint YOK): endpoint adları (``home``, ``login``, ``leaderboard`` ...)
şablonlardaki ``url_for`` çağrıları ve ``login_manager.login_view`` ile uyumlu kalır.
Kayıt sırası eski tek dosyalık routes/views.py ile aynıdır.
"""
from routes import (
    pages,
    auth_routes,
    pricing,
    portfolios,
    optimize,
    performance,
    compare,
    forecast_summary,
    macro,
    ipo,
)
from routes import account, admin, legal, market


def register_all(app):
    pages.register_routes(app)             # ana sayfa + canlı BIST30 şeridi
    auth_routes.register_routes(app)       # giriş / kayıt / çıkış
    pricing.register_routes(app)           # abonelik / ödeme sayfaları
    portfolios.register_routes(app)        # kayıtlı portföyler, yarışma, liderlik tablosu
    optimize.register_routes(app)          # MPT / ML optimizasyonu, tek hisse tahmini
    performance.register_routes(app)       # model performans metrikleri
    compare.register_routes(app)           # MPT vs AI/ML karşılaştırma
    forecast_summary.register_routes(app)  # tahmin özeti + portföy karnesi
    macro.register_routes(app)             # çöküş radarı + makro panel
    ipo.register_routes(app)               # halka arz tahminleri
    account.register_routes(app)   # hesap: sifre sifirlama, dogrulama, ayarlar
    admin.register_routes(app)     # admin paneli + abonelik altyapisi
    legal.register_routes(app)     # KVKK, kullanim kosullari, risk bildirimi
    market.register_routes(app)    # GitHub Actions tahmin verisi durumu (API + sablon yardimcisi)
