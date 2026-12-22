"""
Piyasa verisi (GitHub Actions tahminleri) durum uçları.

- GET /api/market_data_status   herkese açık, salt-okunur JSON (gizli bilgi yok)
- Şablonlar için ``market_data_status()`` yardımcısı (istek başına bir kez okunur)

Senkronizasyonun kendisi market_sync.py'dedir; elle tetikleme admin panelindedir
(POST /admin/market-sync, routes/admin.py).
"""
import logging

from flask import g, jsonify

import market_sync

logger = logging.getLogger(__name__)

# Herkese açık API'de gösterilen alanlar (run_url / son sonuç ayrıntısı yalnızca admin panelinde)
PUBLIC_FIELDS = (
    "enabled", "last_sync", "last_check", "updated_at", "weekly_forecast_date",
    "weekly_forecast_display", "monthly_updated_at", "last_job", "source",
    "age_days", "stale", "stale_after_days", "last_error",
)


def _status_for_request():
    """Bir istekte birden fazla şablon parçası çağırsa da DB'yi bir kez okur."""
    cached = getattr(g, "_market_data_status", None)
    if cached is None:
        try:
            cached = market_sync.get_status()
        except Exception as exc:  # sayfa render'ı asla bozulmasın
            logger.warning("Piyasa verisi durumu alinamadi: %s", exc)
            cached = {}
        g._market_data_status = cached
    return cached


def public_status():
    status = _status_for_request()
    return {k: status.get(k) for k in PUBLIC_FIELDS}


def register_routes(app):
    @app.context_processor
    def _market_data_context():
        return {"market_data_status": _status_for_request}

    @app.route("/api/market_data_status", methods=["GET"])
    def api_market_data_status():
        return jsonify(public_status()), 200, {"Cache-Control": "no-store"}
