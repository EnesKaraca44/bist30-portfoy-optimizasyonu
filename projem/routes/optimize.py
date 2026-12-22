"""Portföy optimizasyonu (MPT, BIST30 ML, vade bazlı ML) ve tek hisse tahmini."""
import json
import sqlite3

import numpy as np
import pandas as pd
from flask import request, jsonify
from flask_login import login_required, current_user

from config import BIST30_TICKERS
from portfolio.optimizer import (
    get_bist30_data_inputs,
    get_bist30_ml_with_horizon,
    run_monte_carlo_simulation,
)
from routes._common import DB_NAME, GENERIC_SERVER_ERROR, logger
from services.helpers import normalize_horizon_months
from services.charts import simulate_future_wealth, calculate_mpt, generate_backtest_chart


def register_routes(app):
    @app.route('/optimize', methods=['POST'])
    @login_required
    def optimize_portfolio():
        try:
            data = request.json
            tickers = data.get('tickers') 
            if not tickers:
                return jsonify({'error': 'Tickers listesi gerekli.'}), 400
        
            max_sharpe, min_risk, graph_json = calculate_mpt(tickers)
        
            if max_sharpe is None:
                # calculate_mpt hata durumunda (None, None, mesaj) döndürür
                raw_msg = graph_json if isinstance(graph_json, str) else ''
                logger.warning("MPT hesaplanamadı: %s", raw_msg)
                if raw_msg.startswith('Hata:'):
                    return jsonify({'error': raw_msg}), 500
                return jsonify({'error': 'Seçilen hisseler için veri alınamadı. Lütfen hisse kodlarını kontrol edin.'}), 500

            return jsonify({
                'max_sharpe_portfolio': max_sharpe,
                'min_risk_portfolio': min_risk,
                'graph_json': graph_json
            })
        
        except Exception:
            logger.exception("MPT optimizasyonu başarısız")
            return jsonify({'error': GENERIC_SERVER_ERROR}), 500

    @app.route('/optimize_bist30_ml', methods=['GET'])
    @login_required
    def optimize_bist30_portfolio_ml():
        try:
            # --- ERİŞİM KONTROLÜ ---
            if not current_user.is_admin and not current_user.is_premium:
                if current_user.demo_used:
                    return jsonify({
                        'error': 'DEMO_EXPIRED', 
                        'message': 'Demo kullanım hakkınız dolmuştur. Yeni analizler için Premium aboneliğe geçmelisiniz.'
                    }), 403
            
                # Demo kullanıldı olarak işaretle
                conn = sqlite3.connect(DB_NAME)
                c = conn.cursor()
                c.execute("UPDATE users SET demo_used = 1 WHERE id = ?", (current_user.id,))
                conn.commit()
                conn.close()
            # --- KRİTİK: DOĞRU SIRA ---
            ml_ret, cl_ret, cl_cov, ml_cov = get_bist30_data_inputs()
        
            ml_max_sharpe, ml_min_risk, ml_graph = run_monte_carlo_simulation(
                ml_ret, ml_cov, BIST30_TICKERS, "BIST 30 (ML Destekli)"
            )
            cl_max_sharpe, cl_min_risk, _ = run_monte_carlo_simulation(
                cl_ret, cl_cov, BIST30_TICKERS, "BIST 30 (Klasik)"
            )

            # --- NaN hatası burada çözüldü ---
            sim_graph, sim_stats = simulate_future_wealth(
                ml_max_sharpe['Getiri'], ml_max_sharpe['Risk']
            )
        
            return jsonify({
                'ml_max_sharpe': ml_max_sharpe.to_dict(),
                'ml_min_risk': ml_min_risk.to_dict(),
                'graph_json': ml_graph,
                'classic_max_sharpe': cl_max_sharpe.to_dict(),
                'classic_min_risk': cl_min_risk.to_dict(),
                'simulation_graph': sim_graph,
                'simulation_stats': sim_stats
            })
        
        except Exception:
            logger.exception("ML optimizasyonu başarısız (%s)", request.path)
            return jsonify({'error': GENERIC_SERVER_ERROR}), 500

    @app.route('/optimize_bist30_ml_with_horizon', methods=['GET'])
    @login_required
    def optimize_bist30_ml_with_horizon():
        """
        Seçilen tahmin ufku için BIST 30 ML optimizasyonu
        Query param: months (1, 3, 6, 12), top_n (3, 5, 10, 30)
        """
        try:
            months = normalize_horizon_months(request.args.get('months', 12), default=12)
            top_n_raw = request.args.get('top_n', '30')
            try:
                top_n = int(top_n_raw)
                if top_n not in (3, 5, 10, 30):
                    top_n = 30
            except (ValueError, TypeError):
                top_n = 30
        
            risk_profile = request.args.get('risk_profile', 'medium')
        
            # --- ERİŞİM KONTROLÜ ---
            if not current_user.is_admin and not current_user.is_premium:
                if months > 1:
                    return jsonify({
                        'error': 'PERMISSION_DENIED',
                        'message': '3, 6 ve 12 aylık vade tahminleri sadece Premium üyelere özeldir.'
                    }), 403
        
            # Seçilen ufuk için ML tahminleri al
            ml_ret, cl_ret, cl_cov, ml_cov, prices_df = get_bist30_ml_with_horizon(months)

            from forecasting.weekly_pipeline import (
                detect_market_regime_from_panel,
                get_portfolio_strategy_for_regime,
                apply_regime_adjustment,
            )
            from forecasting.batch_pipeline import build_regime_explanation_for_user
            returns_panel = prices_df.pct_change().dropna()
            market_regime = detect_market_regime_from_panel(prices_df, returns_panel)
            mc_strategy = get_portfolio_strategy_for_regime(market_regime)
            ml_ret = pd.Series(
                {t: apply_regime_adjustment(float(v), market_regime) for t, v in ml_ret.items()}
            )
        
            # Önce tam 30 hisse ile optimizasyon yap
            all_tickers = list(ml_ret.index)
            ml_max_full, ml_min_risk_full, ml_graph = run_monte_carlo_simulation(
                ml_ret.values, ml_cov.values, all_tickers, f"BIST 30 ML ({months} Ay)",
                months=months, strategy=mc_strategy,
            )
            cl_max_full, cl_min_risk_full, _ = run_monte_carlo_simulation(
                cl_ret.values, cl_cov.values, all_tickers, f"BIST 30 Klasik ({months} Ay)",
                months=months, strategy="max_sharpe",
            )
        
            # Hisse sayısına göre revizyon: 30 hisselik ağırlıklardan top N al, doğrudan o hisseler üzerinde yeniden optimize et
            meta = ['Getiri', 'Risk', 'SharpeOrani']
            weights_series = ml_max_full.drop(labels=meta, errors='ignore')
            if top_n < 30 and len(weights_series) > top_n:
                top_by_weight = weights_series.sort_values(ascending=False).head(top_n)
                top_tickers = list(top_by_weight.index)
            
                # Seçilen top N hisse için verileri dilimle
                ml_ret_sliced = ml_ret[top_tickers]
                ml_cov_sliced = ml_cov.loc[top_tickers, top_tickers]
                cl_ret_sliced = cl_ret[top_tickers]
                cl_cov_sliced = cl_cov.loc[top_tickers, top_tickers]
            
                # Dilimlenmiş hisseler üzerinde doğrudan optimizasyon yap (böylece dinamik kısıtlar uygulanır ve eşit ağırlık engellenir)
                ml_max_sliced, ml_min_sliced, ml_graph = run_monte_carlo_simulation(
                    ml_ret_sliced.values, ml_cov_sliced.values, top_tickers, f"BIST 30 ML ({months} Ay - {top_n} Hisse)",
                    months=months, strategy=mc_strategy,
                )
                cl_max_sliced, cl_min_sliced, _ = run_monte_carlo_simulation(
                    cl_ret_sliced.values, cl_cov_sliced.values, top_tickers, f"BIST 30 Klasik ({months} Ay - {top_n} Hisse)",
                    months=months
                )
            
                # Tüm 30 hisselik formatta boş ağırlık serileri oluştur
                ml_max_sharpe = pd.Series(0.0, index=all_tickers)
                ml_min_risk = pd.Series(0.0, index=all_tickers)
                cl_max_full = pd.Series(0.0, index=all_tickers)
                cl_min_risk = pd.Series(0.0, index=all_tickers)
            
                # Optimize edilen ağırlıkları ata
                for t in top_tickers:
                    ml_max_sharpe[t] = ml_max_sliced[t]
                    ml_min_risk[t] = ml_min_sliced[t]
                    cl_max_full[t] = cl_max_sliced[t]
                    cl_min_risk[t] = cl_min_sliced[t]
                
                # Performans metriklerini ata
                for m_key in meta:
                    ml_max_sharpe[m_key] = ml_max_sliced[m_key]
                    ml_min_risk[m_key] = ml_min_sliced[m_key]
                    cl_max_full[m_key] = cl_max_sliced[m_key]
                    cl_min_risk[m_key] = cl_min_sliced[m_key]
                
                valid_tickers = top_tickers
            else:
                ml_max_sharpe = ml_max_full
                ml_min_risk = ml_min_risk_full
                cl_max_full = cl_max_full
                cl_min_risk = cl_min_risk_full
                valid_tickers = all_tickers
        
            regime_label = market_regime.get("regime", "sideways")
            regime_info = build_regime_explanation_for_user(
                market_regime, mc_strategy, risk_profile=risk_profile,
            )

            # Seçilen risk profiline göre hedef portföyü belirle
            if risk_profile == 'low':
                selected_portfolio = ml_min_risk
            elif risk_profile == 'high':
                selected_portfolio = ml_max_sharpe
            else: # medium
                # Dengeli portföy: %50 max sharpe, %50 min risk
                selected_portfolio = (ml_max_sharpe.drop(labels=meta, errors='ignore') * 0.5) + (ml_min_risk.drop(labels=meta, errors='ignore') * 0.5)
                # Meta verileri ekle
                for m_key in meta:
                    selected_portfolio[m_key] = (ml_max_sharpe[m_key] * 0.5) + (ml_min_risk[m_key] * 0.5)

            explain_text = regime_info["full_explain_text"]
            
            # Backtest grafiğini oluştur
            backtest_graph = generate_backtest_chart(selected_portfolio.drop(labels=meta, errors='ignore'), prices_df)
        
            return jsonify({
                'ml_max_sharpe': ml_max_sharpe.to_dict(),
                'ml_min_risk': ml_min_risk.to_dict(),
                'selected_portfolio': selected_portfolio.to_dict(),
                'explain_text': explain_text,
                'backtest_graph_json': backtest_graph,
                'graph_json': ml_graph,
                'classic_max_sharpe': cl_max_full.to_dict(),
                'classic_min_risk': cl_min_risk.to_dict(),
                'horizon_months': months,
                'top_n': len(valid_tickers),
                'market_regime': regime_label,
                'optimization_strategy': mc_strategy,
                'regime_info': regime_info,
            })
        
        except Exception:
            logger.exception("ML optimizasyonu başarısız (%s)", request.path)
            return jsonify({'error': GENERIC_SERVER_ERROR}), 500
    

    @app.route('/get_single_stock_forecast', methods=['GET'])
    @login_required
    def get_single_stock_forecast():
        """
        Bireysel hisse için ML tahmini (Backtest'teki başarılı model mantığı ile)
        Veritabanındaki final_forecasts değerini kullanır (ARIMA+BL+LSTM ensemble)
        """
        ticker = request.args.get('ticker')
        months = normalize_horizon_months(request.args.get('months', 12), default=12)
        if not ticker:
            return jsonify({'error': 'Ticker gerekli.'}), 400
    
        # --- ERİŞİM KONTROLÜ: Ücretsiz hesaplar istediği 2 hisseyi ücretsiz görür ---
        if not current_user.is_admin and not current_user.is_premium:
            conn_acc = sqlite3.connect(DB_NAME)
            c_acc = conn_acc.cursor()
            c_acc.execute("SELECT free_stock_views FROM users WHERE id = ?", (current_user.id,))
            row = c_acc.fetchone()
            free_list = []
            if row and row[0]:
                try:
                    free_list = json.loads(row[0]) if isinstance(row[0], str) else (row[0] or [])
                except (ValueError, TypeError):
                    free_list = []
            if not isinstance(free_list, list):
                free_list = []
            free_list = [t for t in free_list if t][:2]  # Max 2, temizle

            if ticker not in free_list and len(free_list) >= 2:
                conn_acc.close()
                return jsonify({
                    'error': 'PERMISSION_DENIED',
                    'message': f'{ticker} tahmini Premium üyeliğe özeldir. Ücretsiz hesaplar istediği 2 hisseyi görüntüleyebilir; 2 hisse kotanızı kullandınız.'
                }), 403

            # Yeni hisse görüntüleniyorsa listeye ekle
            if ticker not in free_list and len(free_list) < 2:
                free_list.append(ticker)
                c_acc.execute("UPDATE users SET free_stock_views = ? WHERE id = ?", (json.dumps(free_list), current_user.id))
                conn_acc.commit()
            conn_acc.close()

        try:
            from db.schema import ensure_beklenen_getiriler_horizon_schema

            conn = sqlite3.connect(DB_NAME)
            ensure_beklenen_getiriler_horizon_schema(conn)
            c = conn.cursor()
            c.execute(
                """
                SELECT tahmini_donem_getiri, tahmini_yillik_getiri, tahmini_yillik_risk, tahmini_bl_getiri
                FROM beklenen_getiriler
                WHERE ticker = ? AND horizon_ay = ?
                """,
                (ticker, months),
            )
            result = c.fetchone()
            if result is None:
                c.execute(
                    """
                    SELECT tahmini_donem_getiri, tahmini_yillik_getiri, tahmini_yillik_risk, tahmini_bl_getiri
                    FROM beklenen_getiriler
                    WHERE ticker = ?
                    ORDER BY horizon_ay DESC
                    LIMIT 1
                    """,
                    (ticker,),
                )
                result = c.fetchone()
            conn.close()
        
            if result:
                period_getiri = result[0] if result[0] is not None else None
                yillik_getiri = result[1] if result[1] is not None else 0
                risk = result[2] if result[2] is not None else 0
                bl_getiri = result[3] if len(result) > 3 and result[3] is not None else None

                if period_getiri is not None and not np.isnan(period_getiri):
                    final_forecast = float(period_getiri)
                else:
                    from portfolio.optimizer import adjust_returns_for_horizon
                    final_forecast = float(adjust_returns_for_horizon(yillik_getiri, months))
            
                # Sharpe oranı hesapla (kullanıcı için bilgilendirme)
                period_risk = risk * np.sqrt(months / 12.0) if risk else 0
                sharpe_ratio = final_forecast / period_risk if period_risk and period_risk > 0 else 0

                from forecasting.weekly_pipeline import calculate_up_probability

                probability_up = calculate_up_probability(final_forecast, period_risk if period_risk else 0.15)

                # Haftalık tahmin varsa onu da göster (daha güncel olasılık)
                weekly_prob = None
                try:
                    conn2 = sqlite3.connect(DB_NAME)
                    c2 = conn2.cursor()
                    c2.execute(
                        """
                        SELECT yukselis_olasiligi, tahmini_getiri
                        FROM tahminler
                        WHERE ticker = ?
                        ORDER BY tahmin_tarihi DESC
                        LIMIT 1
                        """,
                        (ticker,),
                    )
                    row2 = c2.fetchone()
                    conn2.close()
                    if row2 and row2[0] is not None:
                        weekly_prob = round(float(row2[0]) * 100, 1)
                except Exception:
                    pass
            
                return jsonify({
                    'ticker': ticker,
                    'forecast': final_forecast,
                    'risk_forecast': period_risk,
                    'sharpe_ratio': sharpe_ratio,
                    'yillik_getiri': yillik_getiri,
                    'bl_forecast': bl_getiri,
                    'probability_up': round(probability_up * 100, 1),
                    'weekly_probability_up': weekly_prob,
                    'horizon_months': months,
                    'horizon': f'{months} Ay',
                    'description': (
                        f'{months} aylik beklenen getiri tahmini. Yükseliş olasılığı: %{probability_up*100:.0f}. '
                        f'Sharpe Oranı: {sharpe_ratio:.2f}'
                    ),
                })
            else:
                return jsonify({'error': f'{ticker} için ML verisi bulunamadı. Lütfen önce batch_job.py çalıştırın.'}), 404
            
        except Exception:
            logger.exception("Tek hisse tahmini alınamadı")
            return jsonify({'error': 'Tahmin verisi alınamadı. Lütfen daha sonra tekrar deneyin.'}), 500
