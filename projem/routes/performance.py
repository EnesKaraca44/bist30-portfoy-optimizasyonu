"""Model performansı endpoint'leri (metrikler, admin backfill, horizon kontrolü)."""
import sqlite3

from flask import request, jsonify

from routes._common import DB_NAME, admin_required, logger


def register_routes(app):
    # --- MODEL PERFORMANS ENDPOINT'LERİ ---

    @app.route('/get_performance', methods=['GET'])
    def get_performance():
        """
        Model Performansı sayfası için metrikleri getirir.
    
        Query params:
            ticker: Hisse sembolü (opsiyonel, yoksa tüm hisseler)
            start_date: Başlangıç tarihi (opsiyonel)
            end_date: Bitiş tarihi (opsiyonel)
        """
        try:
            from performance_tracker import get_performance_metrics, setup_performance_tables
        
            # Tabloları oluştur (yoksa)
            setup_performance_tables()
        
            ticker = request.args.get('ticker')
            start_date = request.args.get('start_date')
            end_date = request.args.get('end_date')
        
            if ticker:
                # Tek hisse için metrikler
                metrics = get_performance_metrics(ticker, start_date, end_date)
                return jsonify({
                    'ticker': ticker,
                    'metrics': metrics
                })
            else:
                # Tüm hisseler için özet
                conn = sqlite3.connect(DB_NAME)
                c = conn.cursor()
                c.execute("SELECT DISTINCT ticker FROM tahminler ORDER BY ticker")
                tickers = [row[0] for row in c.fetchall()]
                conn.close()
            
                all_metrics = {}
                for t in tickers:
                    metrics = get_performance_metrics(t, start_date, end_date)
                    if metrics['valid_forecasts'] > 0:
                        all_metrics[t] = metrics
            
                return jsonify({
                    'all_tickers': all_metrics,
                    'total_tickers': len(all_metrics)
                })
            
        except Exception:
            logger.exception("Performans metrikleri alınamadı")
            return jsonify({'error': 'Performans metrikleri alınamadı. Lütfen daha sonra tekrar deneyin.'}), 500

    @app.route('/update_performance', methods=['POST'])
    @admin_required
    def update_performance():
        """
        Model Performansı - "Güncelle" butonu.
        Horizon dolmuş tahminler için gerçekleşen getirileri hesaplar (backfill).
    
        Body:
            ticker: Hisse sembolü (opsiyonel, yoksa tüm hisseler)
            horizon_days: Tahmin ufku (varsayılan: 5 gün)
        """
        try:
            from performance_tracker import backfill_actuals_for_ticker, setup_performance_tables, check_horizon_status
        
            # Tabloları oluştur (yoksa)
            setup_performance_tables()
        
            data = request.json or {}
            ticker = data.get('ticker')
            horizon_days = data.get('horizon_days', 5)
            lookback_days = data.get('lookback_days', 30)
        
            if ticker:
                # Tek hisse için backfill
                updated_count = backfill_actuals_for_ticker(ticker, horizon_days, lookback_days)
                return jsonify({
                    'ticker': ticker,
                    'updated_forecasts': updated_count,
                    'message': f'{ticker} için {updated_count} tahmin güncellendi.'
                })
            else:
                # Tüm hisseler için backfill
                conn = sqlite3.connect(DB_NAME)
                c = conn.cursor()
                c.execute("SELECT DISTINCT ticker FROM tahminler ORDER BY ticker")
                tickers = [row[0] for row in c.fetchall()]
                conn.close()
            
                total_updated = 0
                results = {}
                for t in tickers:
                    count = backfill_actuals_for_ticker(t, horizon_days, lookback_days)
                    if count > 0:
                        results[t] = count
                        total_updated += count
            
                return jsonify({
                    'total_updated': total_updated,
                    'ticker_results': results,
                    'message': f'Toplam {total_updated} tahmin güncellendi ({len(results)} hisse).'
                })
            
        except Exception:
            logger.exception("Performans güncellenemedi")
            return jsonify({'error': 'Performans güncellenemedi. Lütfen daha sonra tekrar deneyin.'}), 500

    @app.route('/check_horizon', methods=['GET'])
    def check_horizon():
        """
        Horizon durumunu kontrol et (tahminin doğrulanabilir olup olmadığını gösterir).
    
        Query params:
            ticker: Hisse sembolü
            forecast_date: Tahmin tarihi (ISO format)
            horizon_days: Tahmin ufku (varsayılan: 5 gün)
        """
        try:
            from performance_tracker import check_horizon_status
        
            ticker = request.args.get('ticker')
            forecast_date = request.args.get('forecast_date')
            horizon_days = int(request.args.get('horizon_days', 5))
        
            if not ticker or not forecast_date:
                return jsonify({'error': 'ticker ve forecast_date gerekli.'}), 400
        
            status = check_horizon_status(ticker, forecast_date, horizon_days)
            return jsonify(status)
        
        except Exception:
            logger.exception("Horizon kontrolü yapılamadı")
            return jsonify({'error': 'Horizon kontrolü yapılamadı. Lütfen daha sonra tekrar deneyin.'}), 500
