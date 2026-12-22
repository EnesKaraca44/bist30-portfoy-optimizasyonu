"""Piyasa radarı: BIST100 çöküş olasılığı ve makro stres paneli."""
from flask import jsonify

from routes._common import logger


def register_routes(app):
    from crash_predictor import get_crash_probability

    @app.route('/api/crash_radar', methods=['GET'])
    def api_crash_radar():
        """BIST100 çöküş ihtimalini döndürür."""
        prob, level, msg = get_crash_probability()
        return jsonify({
            'probability': prob,
            'level': level,
            'message': msg
        })

    @app.route('/api/macro_dashboard', methods=['GET'])
    def api_macro_dashboard():
        """Makro stres skoru ve kur/endeks metriklerini döndürür."""
        try:
            from macro_features import get_macro_dashboard
            return jsonify(get_macro_dashboard())
        except Exception:
            logger.exception("Makro verisi alınamadı")
            return jsonify({
                'enabled': False,
                'available': False,
                'message': 'Makro verisi alınamadı.',
            }), 503
