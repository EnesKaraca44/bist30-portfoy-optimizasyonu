"""Klasik MPT ile AI/ML sisteminin karşılaştırılması."""
import pandas as pd
from flask import request, jsonify, render_template
from flask_login import login_required

from config import BIST30_TICKERS
from portfolio.optimizer import get_bist30_ml_with_horizon, run_monte_carlo_simulation
from routes._common import logger
from services.helpers import normalize_horizon_months
from services.charts import calculate_mpt


def register_routes(app):
    # --- KARŞILAŞTIRMA: MPT vs AI/ML ---
    @app.route('/compare')
    def compare_page():
        """Karşılaştırma sayfası"""
        return render_template('compare.html', bist30_list=BIST30_TICKERS)


    @app.route('/api/compare_methods', methods=['POST'])
    @login_required
    def compare_methods():
        """
        Klasik MPT ile AI/ML sistemini karşılaştır
    
        Returns:
            JSON: {
                'mpt': {...},      # Klasik MPT sonuçları
                'aiml': {...},     # AI/ML sistemi sonuçları
                'comparison': {...} # Karşılaştırma metrikleri
            }
        """
        try:
            data = request.json
            months = normalize_horizon_months(data.get('months', 12))
        
            # 1. Klasik MPT Optimizasyonu
            print("[*] Klasik MPT hesaplaniyor...")
            max_sharpe_mpt, min_risk_mpt, _ = calculate_mpt(BIST30_TICKERS)
        
            if max_sharpe_mpt is None:
                return jsonify({'error': 'Klasik MPT hesaplanamadı'}), 500
        
            # 2. AI/ML Sistemi Optimizasyonu
            print("[*] AI/ML sistemi hesaplaniyor...")
            ml_ret, cl_ret, cl_cov, ml_cov = get_bist30_ml_with_horizon(months=months)
        
            # AI/ML için Monte Carlo
            ml_max_sharpe, ml_min_risk, _ = run_monte_carlo_simulation(
                ml_ret, ml_cov, BIST30_TICKERS, 
                f"AI/ML Portfolio Optimization ({months} Months)",
                months=months
            )
        
            # 3. MPT sonuçlarını standart formata çevir
            mpt_formatted = {
                'return': max_sharpe_mpt.get('Getiri', 0),
                'risk': max_sharpe_mpt.get('Risk', 0),
                'sharpe': max_sharpe_mpt.get('SharpeOrani', 0),
                'weights': {k: v for k, v in max_sharpe_mpt.items() 
                           if k not in ['Getiri', 'Risk', 'SharpeOrani']}
            }
        
            # AI/ML sonuçlarını da standart formata çevir (Series ise)
            if isinstance(ml_max_sharpe, pd.Series):
                aiml_formatted = {
                    'return': ml_max_sharpe.get('Getiri', 0),
                    'risk': ml_max_sharpe.get('Risk', 0),
                    'sharpe': ml_max_sharpe.get('SharpeOrani', 0),
                    'weights': {k: v for k, v in ml_max_sharpe.items() 
                               if k not in ['Getiri', 'Risk', 'SharpeOrani']}
                }
            else:
                aiml_formatted = ml_max_sharpe
        
            # Min risk portföylerini de formatlayalım
            if isinstance(min_risk_mpt, pd.Series):
                mpt_min_risk_formatted = {
                    'return': min_risk_mpt.get('Getiri', 0),
                    'risk': min_risk_mpt.get('Risk', 0),
                    'sharpe': min_risk_mpt.get('SharpeOrani', 0),
                    'weights': {k: v for k, v in min_risk_mpt.items() 
                               if k not in ['Getiri', 'Risk', 'SharpeOrani']}
                }
            else:
                mpt_min_risk_formatted = min_risk_mpt
        
            if isinstance(ml_min_risk, pd.Series):
                aiml_min_risk_formatted = {
                    'return': ml_min_risk.get('Getiri', 0),
                    'risk': ml_min_risk.get('Risk', 0),
                    'sharpe': ml_min_risk.get('SharpeOrani', 0),
                    'weights': {k: v for k, v in ml_min_risk.items() 
                               if k not in ['Getiri', 'Risk', 'SharpeOrani']}
                }
            else:
                aiml_min_risk_formatted = ml_min_risk
        
            # 4. Karşılaştırma Metrikleri
            comparison = {
                'return_improvement': round((aiml_formatted['return'] - mpt_formatted['return']) * 100, 2),
                'risk_improvement': round((mpt_formatted['risk'] - aiml_formatted['risk']) * 100, 2),
                'sharpe_improvement': round((aiml_formatted['sharpe'] - mpt_formatted['sharpe']) * 100, 2),
                'mpt_method': 'Geçmiş Ortalama + Markowitz',
                'aiml_method': 'LSTM+ARIMA Ensemble + Black-Litterman',
                'mpt_features': 'Sadece getiri ve risk',
                'aiml_features': '51 teknik gösterge + AI tahminleri'
            }
        
            # 5. Sonuçları döndür
            return jsonify({
                'success': True,
                'mpt': {
                    'name': 'Klasik MPT (Markowitz)',
                    'max_sharpe': mpt_formatted,
                    'min_risk': mpt_min_risk_formatted,
                    'description': 'Geçmiş veri bazlı optimizasyon'
                },
                'aiml': {
                    'name': 'Gelişmiş AI/ML Sistemi',
                    'max_sharpe': aiml_formatted,
                    'min_risk': aiml_min_risk_formatted,
                    'description': 'Deep Learning + Black-Litterman optimizasyon'
                },
                'comparison': comparison,
                'horizon_months': months
            })
        
        except Exception:
            logger.exception("Karşılaştırma yapılamadı")
            return jsonify({'error': 'Karşılaştırma yapılamadı. Lütfen daha sonra tekrar deneyin.'}), 500
