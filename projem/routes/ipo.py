"""Halka arz (IPO) tahmin ve veri endpoint'leri."""
import json
import os

from flask import request, jsonify
from flask_login import login_required

from config import BASE_DIR


def register_routes(app):
    # ipo_predictor, orijinal views.py'deki gibi route kaydı sırasında import edilir.
    from ipo_predictor import (
        get_active_ipos,
        get_ipo_history,
        get_ipo_user_tasks,
        predict_ipo_performance,
        get_ipo_model_dashboard,
        validate_ipo_history,
    )

    def _ipo_data_updated_at(filename):
        path = os.path.join(BASE_DIR, "data", filename)
        try:
            with open(path, encoding="utf-8") as f:
                return json.load(f).get("updated_at")
        except OSError:
            return None

    @app.route('/api/upcoming_ipos', methods=['GET'])
    def api_upcoming_ipos():
        """Yaklaşan halka arz listesi (tam parametrelerle)."""
        return jsonify({
            'ipos': get_active_ipos(),
            'updated_at': _ipo_data_updated_at("upcoming_ipos.json"),
        })

    @app.route('/api/active_ipos', methods=['GET'])
    def api_active_ipos():
        """Geriye uyumluluk — yaklaşan halka arz listesi."""
        return jsonify(get_active_ipos())

    @app.route('/api/ipo_history', methods=['GET'])
    def api_ipo_history():
        """Geçmiş BIST halka arz referans verisi."""
        sector = request.args.get('sector')
        limit = request.args.get('limit', 40, type=int)
        return jsonify({
            'records': get_ipo_history(sector=sector or None, limit=min(limit, 100)),
            'updated_at': _ipo_data_updated_at("ipo_history.json"),
        })

    @app.route('/api/predict_ipo', methods=['POST'])
    @login_required
    def api_predict_ipo():
        """Halka arz tavan süresi tahmini."""
        data = request.json
        if not data:
            return jsonify({"error": "Veri gönderilmedi"}), 400

        ipo_id = data.get('ipo_id')
        size_mln = data.get('size_mln')
        inst_ratio = data.get('inst_ratio')
        discount = data.get('discount')
        sector = data.get('sector')

        result = predict_ipo_performance(
            ipo_id=ipo_id,
            size_mln=size_mln,
            inst_ratio=inst_ratio,
            discount=discount,
            sector=sector,
        )
        if "error" in result and not result.get("success"):
            return jsonify(result), 400

        return jsonify(result)

    @app.route('/api/ipo_backtest', methods=['GET'])
    def api_ipo_backtest():
        """Geçmiş veri doğrulama + leave-one-out backtest + UI açıklamaları."""
        return jsonify(get_ipo_model_dashboard())

    @app.route('/api/ipo_validate', methods=['GET'])
    def api_ipo_validate():
        """Geçmiş halka arz kayıt bütünlük kontrolü."""
        return jsonify(validate_ipo_history())

    @app.route('/api/ipo_user_tasks', methods=['GET'])
    def api_ipo_user_tasks():
        """Kullanıcının manuel tamamlayabileceği IPO görevleri."""
        return jsonify(get_ipo_user_tasks())
