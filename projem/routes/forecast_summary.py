"""Tahmin performans özeti ve portföy performans karnesi (sayfalar + API)."""
import json
import sqlite3

import numpy as np
import pandas as pd
from flask import jsonify, render_template
from flask_login import current_user

from config import BIST30_TICKERS
from routes._common import DB_NAME, GENERIC_SERVER_ERROR, logger


def register_routes(app):
    # --- TAHMİN PERFORMANS ÖZETİ ---
    @app.route('/forecast_summary')
    def forecast_summary_page():
        """Tahmin performans özeti sayfası (Bireysel hisse - diagnostic)"""
        return render_template('forecast_summary.html', bist30_list=BIST30_TICKERS)

    @app.route('/portfolio_performance')
    def portfolio_performance_page():
        """Portföy seviyesinde performans takibi sayfası"""
        return render_template('portfolio_performance.html', bist30_list=BIST30_TICKERS)

    @app.route('/api/forecast_summary', methods=['GET'])
    def get_forecast_summary():
        """
        Model tahminlerinin basit özeti - Herkesin anlayabileceği şekilde
        OTOMATİK BACKFILL YAPILIR!
        """
        try:
            # ÖNCE OTOMATİK BACKFILL YAP (Portföy sayfası gibi!)
            from performance_tracker import backfill_actuals_for_ticker, setup_performance_tables

            # Şema migrasyonu (yukselis_olasiligi kolonu eski DB'lerde olmayabilir)
            setup_performance_tables()

            conn_check = sqlite3.connect(DB_NAME)
            c = conn_check.cursor()
            c.execute("SELECT DISTINCT ticker FROM tahminler WHERE gerceklesen_getiri IS NULL AND tahmin_horizon > 0 AND DATE(tahmin_tarihi) <= date('now', '-5 days')")
            pending_tickers = [row[0] for row in c.fetchall()]
            conn_check.close()
        
            updated_count = 0
            if pending_tickers:
                print(f"[Forecast Summary] {len(pending_tickers)} hisse için backfill yapılıyor...")
                for ticker in pending_tickers:
                    try:
                        count = backfill_actuals_for_ticker(ticker, horizon_days=5, lookback_days=30)
                        if count > 0:
                            updated_count += count
                            print(f"[Forecast Summary] {ticker}: {count} tahmin güncellendi")
                    except Exception as e:
                        print(f"[Forecast Summary] {ticker} backfill hatası: {e}")
                        continue
            
                if updated_count > 0:
                    print(f"[Forecast Summary] Toplam {updated_count} bireysel hisse tahmini güncellendi")
        
            # --- EKLENEN ÖZELLİK: OTOMATİK PORTFÖY TAHMİNİ OLUŞTURMA (FIX #2) ---
            # Eğer bu hafta için hisse tahminleri varsa ama portföy tahmini YOKSA, otomatik oluştur.
            try:
                from datetime import datetime, timedelta
                import weekly_forecast
                from portfolio_performance_tracker import calculate_portfolio_forecast, save_portfolio_forecast
            
                # 1. Bu hafta için güncel tahmin var mı?
                conn_pro = sqlite3.connect(DB_NAME)
                c_pro = conn_pro.cursor()
                # Bu haftanın pazartesisi veya sonrası için tahmin
                today = datetime.now()
                start_of_week = (today - timedelta(days=today.weekday())).strftime('%Y-%m-%d')
            
                c_pro.execute("SELECT count(*) FROM tahminler WHERE tahmin_tarihi >= ?", (start_of_week,))
                forecast_count = c_pro.fetchone()[0]
            
                # 2. Bu hafta için portföy tahmini var mı?
                c_pro.execute("SELECT count(*) FROM portfoy_performans WHERE tahmin_tarihi >= ?", (start_of_week,))
                portfolio_count = c_pro.fetchone()[0]
                # Not: baglanti asagidaki sorgudan SONRA kapatilir (onceden kapatilip
                # tekrar kullaniliyordu ve bu blok hic calismiyordu).
            
                if forecast_count >= 5 and portfolio_count == 0:
                    print(f"[Auto-Portfolio] Hisse tahminleri var ({forecast_count}) ama portföy yok. DB'den hesaplanıyor...")
                    c_pro.execute("""
                        SELECT ticker, tahmini_getiri, yukselis_olasiligi 
                        FROM tahminler 
                        WHERE tahmin_tarihi >= ?
                        ORDER BY tahmin_tarihi DESC
                    """, (start_of_week,))
                    f_rows = c_pro.fetchall()

                    forecasts_dict = {}
                    for r in f_rows:
                        if r[0] not in forecasts_dict and r[1] is not None:
                            forecasts_dict[r[0]] = {
                                'return': float(r[1]),
                                'risk': 0.05,
                                'prob_up': float(r[2]) if r[2] is not None else 0.5
                            }
                
                    if len(forecasts_dict) >= 5:
                        portfolio_forecast = calculate_portfolio_forecast(
                            datetime.now(), 
                            horizon_days=5, 
                            forecasts_dict=forecasts_dict
                        )
                    
                        if portfolio_forecast:
                            save_portfolio_forecast(
                                datetime.now(),
                                horizon_days=5,
                                predicted_return=portfolio_forecast['predicted_return'],
                                weights_dict=portfolio_forecast['weights'],
                                var_95=portfolio_forecast.get('var_95'),
                                portfolio_vol=portfolio_forecast.get('portfolio_vol'),
                                probability_up=portfolio_forecast.get('probability_up'),
                            )
                            print(f"[Auto-Portfolio] BAŞARILI: Portföy tahmini karneye eklendi. Getiri: %{portfolio_forecast['predicted_return']*100:.2f}")
                conn_pro.close()
            except Exception as e:
                print(f"[Auto-Portfolio] HATA: {e}")
                # Ana akışı bozma
                pass
        
            # ŞİMDİ VERİLERİ GETİR
            conn = sqlite3.connect(DB_NAME)
        
            # Tüm tahminleri ve gerçekleşen değerleri çek
            query = """
                SELECT ticker, tahmin_tarihi, tahmini_getiri, gerceklesen_getiri, tahmin_hatasi, yukselis_olasiligi
                FROM tahminler
                ORDER BY ticker, tahmin_tarihi DESC
            """
        
            df_all = pd.read_sql_query(query, conn)
            conn.close()
        
            df = df_all[df_all['gerceklesen_getiri'].notna()]
            df_pending = df_all[df_all['gerceklesen_getiri'].isna()]
        
            if df.empty:
                return jsonify({
                    'success': False,
                    'message': 'Henüz gerçekleşen değer yok. Lütfen önce haftalık tahmin yapın (weekly_forecast.py) ve 5 iş günü bekleyin.',
                    'summary': {},
                    'details': {},
                    'updated': updated_count
                })
        
            # Her hisse için özet
            summary = {}
            details = {}
        
            for ticker in df['ticker'].unique():
                ticker_data = df[df['ticker'] == ticker].copy()
            
                # DÜZELTME: Her hisse için EN SON 3 TAHMİNİ al
                ticker_data = ticker_data.sort_values('tahmin_tarihi', ascending=False).head(3).copy()
            
                # Yüzdelere çevir
                ticker_data['tahmin_yuzde'] = ticker_data['tahmini_getiri'] * 100
                ticker_data['gercek_yuzde'] = ticker_data['gerceklesen_getiri'] * 100
            
                # Yön doğruluğu
                ticker_data['tahmin_yukari'] = ticker_data['tahmin_yuzde'] > 0
                ticker_data['gercek_yukari'] = ticker_data['gercek_yuzde'] > 0
                ticker_data['yon_dogru'] = ticker_data['tahmin_yukari'] == ticker_data['gercek_yukari']
            
                dogru_sayisi = ticker_data['yon_dogru'].sum()
                toplam_sayisi = len(ticker_data)
                basari_orani = (dogru_sayisi / toplam_sayisi * 100) if toplam_sayisi > 0 else 0
                ortalama_hata = ticker_data['tahmin_hatasi'].abs().mean() * 100
            
                # En güncel tahminin yükseliş olasılığı (bekleyen varsa o, yoksa son gerçekleşen)
                ticker_all = df_all[df_all['ticker'] == ticker].sort_values('tahmin_tarihi', ascending=False)
                latest_prob = None
                if not ticker_all.empty:
                    prob_val = ticker_all.iloc[0].get('yukselis_olasiligi')
                    if prob_val is not None and pd.notna(prob_val):
                        latest_prob = round(float(prob_val) * 100, 1)

                latest_return = None
                latest_date = None
                if not ticker_all.empty:
                    ret_val = ticker_all.iloc[0].get('tahmini_getiri')
                    if ret_val is not None and pd.notna(ret_val):
                        latest_return = round(float(ret_val) * 100, 2)
                    date_val = ticker_all.iloc[0].get('tahmin_tarihi')
                    if date_val is not None and pd.notna(date_val):
                        latest_date = str(date_val)[:10]

                summary[ticker] = {
                    'total_forecasts': int(toplam_sayisi),
                    'success_rate': round(basari_orani, 1),
                    'correct_predictions': int(dogru_sayisi),
                    'avg_error': round(ortalama_hata, 2),
                    'probability_up': latest_prob,
                    'predicted_return': latest_return,
                    'latest_date': latest_date
                }
            
                # Detaylı tahminler (son 3 tahmin, en yeni önce)
                details[ticker] = []
            
                # Bekleyenleri ekle
                ticker_pending = df_pending[df_pending['ticker'] == ticker].sort_values('tahmin_tarihi', ascending=False)
                for _, row in ticker_pending.iterrows():
                    prob_val = row.get('yukselis_olasiligi')
                    details[ticker].append({
                        'date': pd.to_datetime(row['tahmin_tarihi']).strftime('%Y-%m-%d'),
                        'predicted': round(row['tahmini_getiri'] * 100, 2),
                        'actual': None,
                        'error': None,
                        'direction_correct': None,
                        'probability_up': round(float(prob_val) * 100, 1) if prob_val is not None and pd.notna(prob_val) else None,
                        'status': 'pending'
                    })
            
                for _, row in ticker_data.iterrows():
                    details[ticker].append({
                        'date': pd.to_datetime(row['tahmin_tarihi']).strftime('%Y-%m-%d'),
                        'predicted': round(row['tahmin_yuzde'], 2),
                        'actual': round(row['gercek_yuzde'], 2),
                        'error': round(abs(row['tahmin_yuzde'] - row['gercek_yuzde']), 2),
                        'direction_correct': bool(row['yon_dogru']),
                        'status': 'completed'
                    })
        
            # Genel özet - HER HİSSE İÇİN SON 3 TAHMİN
            # Her hisse için en son 3 tahmini al ve birleştir
            df_filtered_list = []
            for ticker in df['ticker'].unique():
                ticker_data = df[df['ticker'] == ticker].copy()
                # En son 3 tahmin
                ticker_recent = ticker_data.sort_values('tahmin_tarihi', ascending=False).head(3)
                df_filtered_list.append(ticker_recent)
        
            df_filtered = pd.concat(df_filtered_list, ignore_index=True) if df_filtered_list else pd.DataFrame()
        
            # Genel özet hesapla (son 3 tahmin üzerinden)
            df_filtered['tahmin_yuzde'] = df_filtered['tahmini_getiri'] * 100
            df_filtered['gercek_yuzde'] = df_filtered['gerceklesen_getiri'] * 100
            df_filtered['tahmin_yukari'] = df_filtered['tahmin_yuzde'] > 0
            df_filtered['gercek_yukari'] = df_filtered['gercek_yuzde'] > 0
            df_filtered['yon_dogru'] = df_filtered['tahmin_yukari'] == df_filtered['gercek_yukari']
        
            toplam_tahmin = len(df_filtered)
            toplam_dogru = df_filtered['yon_dogru'].sum()
            genel_basari = (toplam_dogru / toplam_tahmin * 100) if toplam_tahmin > 0 else 0
            genel_hata = df_filtered['tahmin_hatasi'].abs().mean() * 100
        
            # GEÇEN HAFTA (SON TAHMİN) PERFORMANSI
            # Her hisse için en son tahmini al
            df_last_week_list = []
            for ticker in df['ticker'].unique():
                ticker_data = df[df['ticker'] == ticker].copy()
                # En son tahmin
                ticker_last = ticker_data.sort_values('tahmin_tarihi', ascending=False).head(1)
                if len(ticker_last) > 0:
                    df_last_week_list.append(ticker_last)
        
            df_last_week = pd.concat(df_last_week_list, ignore_index=True) if df_last_week_list else pd.DataFrame()
        
            if len(df_last_week) > 0:
                df_last_week['tahmin_yuzde'] = df_last_week['tahmini_getiri'] * 100
                df_last_week['gercek_yuzde'] = df_last_week['gerceklesen_getiri'] * 100
                df_last_week['tahmin_yukari'] = df_last_week['tahmin_yuzde'] > 0
                df_last_week['gercek_yukari'] = df_last_week['gercek_yuzde'] > 0
                df_last_week['yon_dogru'] = df_last_week['tahmin_yukari'] == df_last_week['gercek_yukari']
            
                last_week_tahmin = len(df_last_week)
                last_week_dogru = df_last_week['yon_dogru'].sum()
                last_week_basari = (last_week_dogru / last_week_tahmin * 100) if last_week_tahmin > 0 else 0
                last_week_hata = df_last_week['tahmin_hatasi'].abs().mean() * 100
            else:
                last_week_tahmin = 0
                last_week_dogru = 0
                last_week_basari = 0
                last_week_hata = 0
        
            return jsonify({
                'success': True,
                'updated': updated_count,
                'general': {
                    'total_forecasts': int(toplam_tahmin),
                    'overall_success_rate': round(genel_basari, 1),
                    'correct_predictions': int(toplam_dogru),
                    'avg_error': round(genel_hata, 2),
                    # Geçen hafta (son tahmin) metrikleri
                    'last_week_total': int(last_week_tahmin),
                    'last_week_success_rate': round(last_week_basari, 1),
                    'last_week_correct': int(last_week_dogru),
                    'last_week_avg_error': round(last_week_hata, 2) if last_week_tahmin > 0 else 0
                },
                'summary': summary,
                'details': details
            })
        
        except Exception:
            logger.exception("Tahmin özeti alınamadı")
            return jsonify({'success': False, 'error': GENERIC_SERVER_ERROR}), 500

    @app.route('/api/portfolio_performance', methods=['GET'])
    def get_portfolio_performance():
        """
        Portföy seviyesinde performans metrikleri.
        Giriş zorunlu. Ücretsiz kullanıcılar sadece en güncel 1 haftayı görür.
        """
        if not current_user.is_authenticated:
            return jsonify({'success': False, 'error': 'UNAUTHORIZED', 'message': 'Haftalık tahminleri görmek için giriş yapın.'}), 401
        try:
            from portfolio_performance_tracker import (
                setup_portfolio_performance_table,
                backfill_portfolio_performance
            )
        
            setup_portfolio_performance_table()
        
            # Backfill yap (eksik verileri doldur)
            updated = backfill_portfolio_performance(lookback_days=30)
        
            # Verileri çek (hem gerçekleşen hem de henüz gerçekleşmeyen tahminleri göster)
            conn = sqlite3.connect(DB_NAME)
            query = """
                SELECT tahmin_tarihi, tahmin_horizon, portfoy_tahmini_getiri, 
                       portfoy_gerceklesen_getiri, portfoy_hatasi, portfoy_agirliklari,
                       benchmark_getiri, alpha, var_95, portfoy_vol, yukselis_olasiligi
                FROM portfoy_performans
                ORDER BY tahmin_tarihi DESC
            """
        
            df = pd.read_sql_query(query, conn)
            conn.close()
        
            if df.empty:
                return jsonify({
                    'success': False,
                    'message': 'Henüz portföy performans verisi yok. Lütfen önce haftalık tahmin yapın.',
                    'updated': updated
                })
        
            # Gerçekleşen değeri olan ve olmayan kayıtları ayır
            df_completed = df[df['portfoy_gerceklesen_getiri'].notna()]
            df_pending = df[df['portfoy_gerceklesen_getiri'].isna()]
        
            # Genel istatistikler (sadece gerçekleşen değerleri olanlar için)
            if len(df_completed) > 0:
                df_completed['tahmin_yuzde'] = df_completed['portfoy_tahmini_getiri'] * 100
                df_completed['gercek_yuzde'] = df_completed['portfoy_gerceklesen_getiri'] * 100
                df_completed['piyasa_yonu_dogru'] = (
                    np.sign(df_completed['portfoy_gerceklesen_getiri']) == np.sign(df_completed['benchmark_getiri'])
                )
                df_completed['benchmark_gecildi'] = df_completed['alpha'] > 0
                # Yön doğruluğunu benchmark bazlı hesapla:
                # predicted_alpha = tahmin - benchmark, actual_alpha = gerçekleşen - benchmark
                # Eğer benchmark verisi yoksa eski mutlak yön kıyası fallback olarak kullanılır.
                df_completed['predicted_alpha'] = df_completed['portfoy_tahmini_getiri'] - df_completed['benchmark_getiri']
                df_completed['actual_alpha'] = df_completed['portfoy_gerceklesen_getiri'] - df_completed['benchmark_getiri']
                benchmark_available = df_completed['benchmark_getiri'].notna()
                df_completed['yon_dogru'] = np.where(
                    benchmark_available,
                    np.sign(df_completed['predicted_alpha']) == np.sign(df_completed['actual_alpha']),
                    (df_completed['portfoy_tahmini_getiri'] > 0) == (df_completed['portfoy_gerceklesen_getiri'] > 0)
                )
                # Kullanıcıya gösterilecek ana metrik: benchmark'ı geçme oranı (alpha > 0)
                beat_series = df_completed['benchmark_gecildi'].dropna()
                benchmark_beat_rate = float(beat_series.mean() * 100) if len(beat_series) > 0 else 0.0
                market_dir_series = df_completed.loc[df_completed['benchmark_getiri'].notna(), 'piyasa_yonu_dogru']
                market_direction_rate = float(market_dir_series.mean() * 100) if len(market_dir_series) > 0 else 0.0
                alpha_dir_series = df_completed.loc[df_completed['benchmark_getiri'].notna(), 'yon_dogru']
                alpha_direction_rate = float(alpha_dir_series.mean() * 100) if len(alpha_dir_series) > 0 else 0.0
            
                toplam_tahmin = len(df_completed)
                toplam_dogru = df_completed['yon_dogru'].sum()
                genel_basari = (toplam_dogru / toplam_tahmin * 100) if toplam_tahmin > 0 else 0
                genel_hata = df_completed['portfoy_hatasi'].abs().mean() * 100
            
                # Alpha (benchmark'a göre)
                avg_alpha = df_completed['alpha'].mean() * 100 if 'alpha' in df_completed.columns and df_completed['alpha'].notna().any() else None

                # Kümülatif Portföy - Benchmark Farkı (19.12.2025'ten itibaren)
                baslangic = pd.Timestamp('2025-12-19')
                df_from_start = df_completed[pd.to_datetime(df_completed['tahmin_tarihi']).dt.date >= baslangic.date()]
                if len(df_from_start) > 0 and 'alpha' in df_from_start.columns and df_from_start['alpha'].notna().any():
                    cumulative_diff = float((df_from_start['alpha'] * 100).sum())
                else:
                    cumulative_diff = None
            else:
                # Henüz gerçekleşen değer yok
                toplam_tahmin = 0
                toplam_dogru = 0
                genel_basari = 0
                benchmark_beat_rate = 0
                market_direction_rate = 0
                alpha_direction_rate = 0
                genel_hata = 0
                avg_alpha = None
                cumulative_diff = None
        
            # Detaylar (tüm kayıtlar - hem gerçekleşen hem bekleyen)
            details = []
        
            def _risk_fields(row):
                var_val = row.get('var_95') if hasattr(row, 'get') else None
                vol_val = row.get('portfoy_vol') if hasattr(row, 'get') else None
                prob_val = row.get('yukselis_olasiligi') if hasattr(row, 'get') else None
                return {
                    'var_95': round(float(var_val) * 100, 2) if var_val is not None and pd.notna(var_val) else None,
                    'portfolio_vol': round(float(vol_val) * 100, 2) if vol_val is not None and pd.notna(vol_val) else None,
                    'probability_up': round(float(prob_val) * 100, 1) if prob_val is not None and pd.notna(prob_val) else None,
                }

            # Önce gerçekleşen değerleri olanlar
            if len(df_completed) > 0:
                for _, row in df_completed.iterrows():
                    risk = _risk_fields(row)
                    details.append({
                        'date': pd.to_datetime(row['tahmin_tarihi']).strftime('%Y-%m-%d'),
                        'predicted': round(row['portfoy_tahmini_getiri'] * 100, 2),
                        'actual': round(row['portfoy_gerceklesen_getiri'] * 100, 2),
                        'error': round(row['portfoy_hatasi'] * 100, 2) if pd.notna(row['portfoy_hatasi']) else None,
                        'direction_correct': bool(row['yon_dogru']),
                        'market_direction_correct': bool(row['piyasa_yonu_dogru']) if pd.notna(row['benchmark_getiri']) else None,
                        'beat_benchmark': bool(row['benchmark_gecildi']) if pd.notna(row['alpha']) else None,
                        'benchmark': round(row['benchmark_getiri'] * 100, 2) if pd.notna(row['benchmark_getiri']) else None,
                        'alpha': round(row['alpha'] * 100, 2) if pd.notna(row['alpha']) else None,
                        'weights': json.loads(row['portfoy_agirliklari']) if row['portfoy_agirliklari'] else None,
                        'status': 'completed',
                        **risk,
                    })
        
            # Sonra bekleyen tahminler (henüz gerçekleşmemiş)
            for _, row in df_pending.iterrows():
                risk = _risk_fields(row)
                details.append({
                    'date': pd.to_datetime(row['tahmin_tarihi']).strftime('%Y-%m-%d'),
                    'predicted': round(row['portfoy_tahmini_getiri'] * 100, 2),
                    'actual': None,
                    'error': None,
                    'direction_correct': None,
                    'market_direction_correct': None,
                    'beat_benchmark': None,
                    'benchmark': None,
                    'alpha': None,
                    'weights': json.loads(row['portfoy_agirliklari']) if row['portfoy_agirliklari'] else None,
                    'status': 'pending',
                    'horizon': int(row['tahmin_horizon']),
                    **risk,
                })
        
            # Detayları tarihe göre (en yeni en üstte) sırala
            details.sort(key=lambda x: x['date'], reverse=True)

            # Haftalık bülten için: GELECEK haftanın tahmini (pending) öncelikli
            # Pending = henüz gerçekleşmemiş = gelecek hafta tahmini; Completed = geçmiş hafta gerçekleşmiş
            pending_list = [d for d in details if d['status'] == 'pending']
            latest_for_bulletin = max(pending_list, key=lambda x: x['date']) if pending_list else (max(details, key=lambda x: x['date']) if details else None)
        
            is_premium_user = current_user.is_authenticated and (current_user.is_premium or current_user.is_admin)
        
            return jsonify({
                'success': True,
                'updated': updated,
                'is_premium_user': is_premium_user,
                'latest_portfolio': latest_for_bulletin,
                'general': {
                    'total_forecasts': int(toplam_tahmin),
                    'overall_success_rate': round(benchmark_beat_rate, 1),
                    'correct_predictions': int(toplam_dogru),
                    'benchmark_beats': int(beat_series.sum()) if len(df_completed) > 0 else 0,
                    'market_direction_rate': round(market_direction_rate, 1),
                    'alpha_direction_rate': round(alpha_direction_rate, 1),
                    'avg_error': round(genel_hata, 2),
                    'avg_alpha': round(avg_alpha, 2) if avg_alpha is not None else None,
                    'cumulative_diff': round(cumulative_diff, 2) if cumulative_diff is not None else None
                },
                'details': details
            })
        
        except Exception:
            logger.exception("Portföy performansı alınamadı")
            return jsonify({'success': False, 'error': GENERIC_SERVER_ERROR}), 500
