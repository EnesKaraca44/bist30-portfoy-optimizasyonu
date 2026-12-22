"""Abonelik / fiyatlandırma sayfaları (ödeme entegrasyonu henüz yok)."""
from flask import request, render_template


def register_routes(app):
    @app.route('/abonelik')
    def abonelik():
        """Premium abonelik / fiyatlandırma sayfası"""
        return render_template('abonelik.html')


    @app.route('/odeme')
    def odeme():
        """Ödeme sayfası (online odeme henuz yok: plan secimi abonelik sayfasinda vurgulanir, premium admin panelinden verilir)"""
        plan = request.args.get('plan', 'monthly')
        return render_template('abonelik.html', plan=plan)
