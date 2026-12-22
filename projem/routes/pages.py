"""Ana sayfa ve üst bardaki canlı BIST30 şeridi."""
import numpy as np
import pandas as pd
import yfinance as yf
from flask import jsonify, render_template
from flask_login import current_user

from config import BIST30_TICKERS
from routes._common import logger


def register_routes(app):
    @app.route('/')
    def home():
        if current_user.is_authenticated:
            return render_template('index.html', bist30_list=BIST30_TICKERS, user=current_user)
        else:
            return render_template('landing.html')

    @app.route('/api/bist30_live', methods=['GET'])
    def bist30_live():
        """Üst barda gösterilecek canlı BIST30 özet verileri."""
        try:
            data = yf.download(BIST30_TICKERS, period='5d', interval='1d', progress=False)['Close']
            if data is None or data.empty:
                return jsonify({'success': False, 'message': 'Canlı veri alınamadı.'}), 503

            # Tek sembol durumunda Series gelebilir
            if isinstance(data, pd.Series):
                data = data.to_frame(name=BIST30_TICKERS[0])

            data = data.ffill().dropna(axis=1, how='all')
            if data.shape[0] < 2:
                return jsonify({'success': False, 'message': 'Yeterli fiyat geçmişi yok.'}), 503

            last = data.iloc[-1]
            prev = data.iloc[-2]

            ticker_rows = []
            for t in data.columns:
                last_price = float(last[t]) if pd.notna(last[t]) else None
                prev_price = float(prev[t]) if pd.notna(prev[t]) else None
                if not last_price or not prev_price or prev_price <= 0:
                    continue
                change_pct = ((last_price / prev_price) - 1) * 100.0
                ticker_rows.append({
                    'ticker': t,
                    'price': round(last_price, 2),
                    'change_pct': round(change_pct, 2)
                })

            if not ticker_rows:
                return jsonify({'success': False, 'message': 'Geçerli canlı veri bulunamadı.'}), 503

            # Tüm BIST30 listesini, orijinal sıra ile döndür
            ticker_map = {x['ticker']: x for x in ticker_rows}
            full_tickers = [ticker_map[t] for t in BIST30_TICKERS if t in ticker_map]

            # Basit endeks proxy: BIST30 hisselerinin eşit ağırlıklı ortalama günlük değişimi
            avg_change = float(np.mean([x['change_pct'] for x in ticker_rows])) if ticker_rows else 0.0
            return jsonify({
                'success': True,
                'as_of': pd.to_datetime(data.index[-1]).strftime('%Y-%m-%d'),
                'bist30_avg_change_pct': round(avg_change, 2),
                'tickers': full_tickers
            })
        except Exception:
            logger.exception("Canlı BIST30 verisi alınamadı")
            return jsonify({'success': False, 'message': 'Canlı veri alınamadı. Lütfen daha sonra tekrar deneyin.'}), 503
