"""
Model Selector Modülü
Her hisse için ARIMA / LSTM / Ensemble performansını ölçer ve dinamik ensemble
ağırlıkları hesaplar.

Veri kaynağı: ``tahminler`` tablosundaki bileşen tahmin kolonları
(arima_tahmini_getiri, bl_tahmini_getiri, lstm_tahmini_getiri) ve yayınlanan
ensemble tahmini (tahmini_getiri). Sadece gerçekleşen getirisi dolmuş satırlar
kullanılır; bileşen kolonları olmayan eski satırlar hesaba katılmaz.

Ağırlık kuralları:
- Ensemble'a giren iki girdi karşılaştırılır: ARIMA tarafı (BL ile dengelenmiş
  ARIMA görüşü; yoksa ham ARIMA) ve LSTM. İkisinin birlikte bulunduğu satırlar
  (eşleştirilmiş örnek) kullanılır, böylece iki model aynı haftalarda ölçülür.
- Eşleştirilmiş örnek MIN_FORECASTS_FOR_METRICS'ten azsa 50/50 (veri yok).
- Aksi halde ham ağırlık (ters hata / yön doğruluğu) n küçükken 50/50'ye doğru
  büzülür: w = 0.5 + n/(n+K) * (w_ham - 0.5), ardından [0.2, 0.8] aralığına kırpılır.
"""
import sqlite3
import warnings

import numpy as np
import pandas as pd

warnings.filterwarnings('ignore')

from config import DB_PATH as DB_NAME, BIST30_TICKERS

# Metrik hesaplamak için gereken minimum gerçekleşmiş tahmin sayısı
MIN_FORECASTS_FOR_METRICS = 5
# Büzülme (shrinkage) sabiti: n = K iken ham ağırlığın yarısı uygulanır
WEIGHT_SHRINKAGE_K = 10
# Ağırlık sınırları (tek modele aşırı güveni önler)
MIN_MODEL_WEIGHT = 0.2
MAX_MODEL_WEIGHT = 0.8
DEFAULT_WEIGHTS = {'arima': 0.5, 'lstm': 0.5}
_EPS = 1e-6

# Model adı -> tahmin kolonu (gerçekleşen getiri ile karşılaştırılır)
MODEL_COLUMNS = {
    'ARIMA': 'arima_tahmini_getiri',
    'BL': 'bl_tahmini_getiri',
    'LSTM': 'lstm_tahmini_getiri',
    'Ensemble': 'tahmini_getiri',
}
COMPONENT_COLUMNS = ('arima_tahmini_getiri', 'bl_tahmini_getiri', 'lstm_tahmini_getiri')


def _empty_metrics(count=0):
    return {
        'mae': np.nan,
        'rmse': np.nan,
        'direction_accuracy': np.nan,
        'count': int(count),
        'available': False,
    }


def _metrics_from_arrays(predicted, actual):
    """
    Tahmin ve gerçekleşen dizilerinden MAE/RMSE/yön doğruluğu.
    NaN çiftleri atılır; MIN_FORECASTS_FOR_METRICS'ten az çift varsa metrikler
    NaN döner (0 değil) — "veri yok" ile "yanlış tahmin" karışmasın.
    """
    pred = pd.to_numeric(pd.Series(predicted), errors='coerce').to_numpy(dtype=float)
    act = pd.to_numeric(pd.Series(actual), errors='coerce').to_numpy(dtype=float)
    mask = np.isfinite(pred) & np.isfinite(act)
    pred, act = pred[mask], act[mask]
    count = int(len(pred))
    if count < MIN_FORECASTS_FOR_METRICS:
        return _empty_metrics(count)
    errors = np.abs(act - pred)
    return {
        'mae': float(errors.mean()),
        'rmse': float(np.sqrt((errors ** 2).mean())),
        'direction_accuracy': float(((pred > 0) == (act > 0)).mean()),
        'count': count,
        'available': True,
    }


def _forecast_metrics(df, pred_col='tahmini_getiri'):
    """Geriye uyumluluk: DataFrame'deki bir tahmin kolonu için metrikler."""
    if df is None or df.empty or pred_col not in df.columns or 'gerceklesen_getiri' not in df.columns:
        return _empty_metrics(0)
    return _metrics_from_arrays(df[pred_col], df['gerceklesen_getiri'])


def get_recent_forecasts(ticker, limit=20, model_type=None):
    """
    Bir hisse için gerçekleşmiş son N tahmini getir (model_tipi bazlı, eski API).

    Args:
        ticker: Hisse sembolü
        limit: Kaç tahmin getirileceği
        model_type: Model tipi filtresi ('ARIMA+BL', 'ARIMA+BL+LSTM' ...)
    """
    try:
        conn = sqlite3.connect(DB_NAME, timeout=30.0)
        try:
            query = """
                SELECT ticker, tahmin_tarihi, tahmini_getiri, gerceklesen_getiri,
                       tahmin_hatasi, model_tipi
                FROM tahminler
                WHERE ticker = ?
                AND gerceklesen_getiri IS NOT NULL
                AND tahmin_hatasi IS NOT NULL
            """
            params = [ticker]
            if model_type:
                query += " AND model_tipi = ?"
                params.append(model_type)
            query += " ORDER BY tahmin_tarihi DESC LIMIT ?"
            params.append(limit)
            return pd.read_sql_query(query, conn, params=params)
        finally:
            conn.close()
    except Exception:
        return pd.DataFrame()


def get_recent_component_forecasts(ticker, limit=20, horizon=None):
    """
    Bileşen tahminleri olan, gerçekleşen getirisi dolmuş son N satır.

    Bileşen kolonlarının hepsi NULL olan (şema öncesi) satırlar hariç tutulur.
    Kolonlar henüz yoksa (migrasyon çalışmamış DB) boş DataFrame döner.
    """
    try:
        conn = sqlite3.connect(DB_NAME, timeout=30.0)
        try:
            any_component = " OR ".join(f"{c} IS NOT NULL" for c in COMPONENT_COLUMNS)
            query = f"""
                SELECT ticker, tahmin_tarihi, tahmin_horizon, model_tipi,
                       tahmini_getiri, gerceklesen_getiri,
                       {', '.join(COMPONENT_COLUMNS)}
                FROM tahminler
                WHERE ticker = ?
                AND gerceklesen_getiri IS NOT NULL
                AND ({any_component})
            """
            params = [ticker]
            if horizon is not None:
                query += " AND tahmin_horizon = ?"
                params.append(int(horizon))
            query += " ORDER BY tahmin_tarihi DESC LIMIT ?"
            params.append(int(limit))
            return pd.read_sql_query(query, conn, params=params)
        finally:
            conn.close()
    except Exception:
        return pd.DataFrame()


def _arima_side(df):
    """Ensemble'a giren ARIMA tarafı: BL ile dengelenmiş görüş, yoksa ham ARIMA."""
    return df['bl_tahmini_getiri'].where(df['bl_tahmini_getiri'].notna(), df['arima_tahmini_getiri'])


def calculate_component_performance(ticker, lookback_forecasts=20, horizon=None, df=None):
    """
    ARIMA / BL / LSTM / Ensemble metrikleri (bileşen kolonlarından).

    Her model kendi kolonunun dolu olduğu satırlarda ölçülür; Ensemble aynı pencere
    (bileşenli son N satır) üzerinde yayınlanan tahmin (tahmini_getiri) ile ölçülür.
    Yeterli veri yoksa metrikler NaN ve available=False ("veri yok").
    """
    if df is None:
        df = get_recent_component_forecasts(ticker, limit=lookback_forecasts, horizon=horizon)
    if df is None or df.empty:
        return {name: _empty_metrics(0) for name in MODEL_COLUMNS}
    return {
        name: _metrics_from_arrays(df[col], df['gerceklesen_getiri'])
        for name, col in MODEL_COLUMNS.items()
    }


def calculate_model_performance(ticker, lookback_forecasts=20):
    """Her model için performans metrikleri (bileşen kolonlarından)."""
    return calculate_component_performance(ticker, lookback_forecasts)


def calculate_model_family_performance(ticker, lookback_forecasts=20):
    """
    Geriye uyumlu ad: ARIMA / LSTM / Ensemble (ve BL) metrikleri.
    Eskiden model_tipi metnine göre filtreleniyordu (ARIMA ve LSTM neredeyse aynı
    ensemble satırlarını görüyordu); artık bileşen kolonlarından hesaplanır.
    """
    return calculate_component_performance(ticker, lookback_forecasts)


def _raw_scores(arima_m, lstm_m, method):
    if method == 'inverse_rmse':
        return 1 / (arima_m['rmse'] + _EPS), 1 / (lstm_m['rmse'] + _EPS)
    if method == 'direction_weighted':
        return (
            arima_m['direction_accuracy'] / (arima_m['mae'] + _EPS),
            lstm_m['direction_accuracy'] / (lstm_m['mae'] + _EPS),
        )
    if method in ('direction', 'direction_accuracy'):
        return arima_m['direction_accuracy'], lstm_m['direction_accuracy']
    # varsayılan: inverse_mae
    return 1 / (arima_m['mae'] + _EPS), 1 / (lstm_m['mae'] + _EPS)


def shrink_weight(raw_weight, n, k=WEIGHT_SHRINKAGE_K):
    """Ham ağırlığı örnek sayısına göre 0.5'e doğru büz: 0.5 + n/(n+k)*(w-0.5)."""
    n = max(int(n), 0)
    lam = n / (n + k) if (n + k) > 0 else 0.0
    return 0.5 + lam * (float(raw_weight) - 0.5)


def calculate_model_weights_detail(ticker, lookback_forecasts=20, method='inverse_mae', df=None):
    """
    Ağırlıklar + hesaplama ayrıntıları.

    Returns:
        dict: arima, lstm (nihai ağırlıklar), n (eşleştirilmiş örnek), raw_arima
              (büzülme öncesi), shrinkage (n/(n+K)), source ('performance' | 'default'),
              arima_metrics, lstm_metrics
    """
    detail = {
        'arima': DEFAULT_WEIGHTS['arima'],
        'lstm': DEFAULT_WEIGHTS['lstm'],
        'n': 0,
        'raw_arima': np.nan,
        'shrinkage': 0.0,
        'source': 'default',
        'arima_metrics': _empty_metrics(0),
        'lstm_metrics': _empty_metrics(0),
    }
    if df is None:
        df = get_recent_component_forecasts(ticker, limit=lookback_forecasts)
    if df is None or df.empty:
        return detail

    arima_pred = _arima_side(df)
    paired = arima_pred.notna() & df['lstm_tahmini_getiri'].notna() & df['gerceklesen_getiri'].notna()
    actual = df.loc[paired, 'gerceklesen_getiri']
    arima_m = _metrics_from_arrays(arima_pred[paired], actual)
    lstm_m = _metrics_from_arrays(df.loc[paired, 'lstm_tahmini_getiri'], actual)
    n = int(paired.sum())
    detail.update({'n': n, 'arima_metrics': arima_m, 'lstm_metrics': lstm_m})

    if not (arima_m['available'] and lstm_m['available']):
        return detail

    a_score, l_score = _raw_scores(arima_m, lstm_m, method)
    total = a_score + l_score
    if not np.isfinite(total) or total <= 0:
        return detail

    raw_arima = float(a_score / total)
    lam = n / (n + WEIGHT_SHRINKAGE_K)
    arima_w = float(np.clip(shrink_weight(raw_arima, n), MIN_MODEL_WEIGHT, MAX_MODEL_WEIGHT))
    detail.update({
        'arima': arima_w,
        'lstm': 1.0 - arima_w,
        'raw_arima': raw_arima,
        'shrinkage': float(lam),
        'source': 'performance',
    })
    return detail


def calculate_model_weights(ticker, lookback_forecasts=20, method='inverse_mae'):
    """
    Performans bazlı model ağırlıkları.

    Args:
        ticker: Hisse sembolü
        lookback_forecasts: Bileşenli son kaç gerçekleşmiş tahmine bakılacağı
        method: 'inverse_mae' | 'inverse_rmse' | 'direction_weighted' | 'direction_accuracy'

    Returns:
        dict: {'arima': w, 'lstm': 1-w}; yeterli veri yoksa {'arima': 0.5, 'lstm': 0.5}
    """
    try:
        detail = calculate_model_weights_detail(ticker, lookback_forecasts, method)
        return {'arima': detail['arima'], 'lstm': detail['lstm']}
    except Exception:
        return dict(DEFAULT_WEIGHTS)


def get_best_model_for_ticker(ticker, lookback_forecasts=20, threshold=0.7):
    """
    Bir hisse için kullanılacak modeli seç.

    Returns:
        tuple: (model_name, weight_or_weights)
            - Tek model: ('ARIMA', 1.0) veya ('LSTM', 1.0)
            - Ensemble: ('Ensemble', {'arima': 0.6, 'lstm': 0.4})
    """
    return _best_from_weights(calculate_model_weights(ticker, lookback_forecasts), threshold)


def _best_from_weights(weights, threshold=0.7):
    if weights['arima'] >= threshold:
        return ('ARIMA', 1.0)
    if weights['lstm'] >= threshold:
        return ('LSTM', 1.0)
    return ('Ensemble', weights)


def get_all_model_weights(tickers, lookback_forecasts=20, method='inverse_mae'):
    """Tüm hisseler için {ticker: {'arima': w, 'lstm': w}}."""
    return {
        ticker: calculate_model_weights(ticker, lookback_forecasts, method)
        for ticker in tickers
    }


def _lowest_mae_model(performance):
    candidates = {
        name: m['mae'] for name, m in performance.items()
        if name in ('ARIMA', 'LSTM', 'Ensemble') and m.get('available')
    }
    if not candidates:
        return None
    return min(candidates, key=candidates.get)


def generate_model_performance_report(tickers=None, lookback_forecasts=20):
    """
    Model performans raporu (hisse başına ARIMA / LSTM / Ensemble).

    NaN metrik = "veri yok" (bileşenli gerçekleşmiş tahmin < MIN_FORECASTS_FOR_METRICS).
    """
    if tickers is None:
        # Sadece güncel BIST30 hisseleri (DB'de endeksten çıkmış eski hisseler de var)
        tickers = list(BIST30_TICKERS)

    report_data = []
    for ticker in tickers:
        df = get_recent_component_forecasts(ticker, limit=lookback_forecasts)
        performance = calculate_component_performance(ticker, lookback_forecasts, df=df)
        detail = calculate_model_weights_detail(ticker, lookback_forecasts, df=df)
        weights = {'arima': detail['arima'], 'lstm': detail['lstm']}
        best_model, _ = _best_from_weights(weights)

        row = {
            'ticker': ticker,
            'best_model': best_model,
            'lowest_mae_model': _lowest_mae_model(performance) or 'veri yok',
            'arima_weight': weights['arima'],
            'lstm_weight': weights['lstm'],
            'weight_n': detail['n'],
            'weight_source': detail['source'],
        }
        for name, prefix in (('ARIMA', 'arima'), ('BL', 'bl'), ('LSTM', 'lstm'), ('Ensemble', 'ensemble')):
            m = performance.get(name, _empty_metrics(0))
            row[f'{prefix}_mae'] = m['mae']
            row[f'{prefix}_direction_acc'] = m['direction_accuracy']
            row[f'{prefix}_count'] = m['count']
        report_data.append(row)

    return pd.DataFrame(report_data)


if __name__ == "__main__":
    print("[*] Model Selector Test")
    print("=" * 60)

    ticker = "AKBNK.IS"

    print(f"\n[*] {ticker} için model performansı:")
    for model_type, metrics in calculate_model_performance(ticker).items():
        if metrics['available']:
            print(f"\n{model_type}:")
            print(f"  MAE: {metrics['mae']:.4f}")
            print(f"  RMSE: {metrics['rmse']:.4f}")
            print(f"  Direction Accuracy: {metrics['direction_accuracy']:.2%}")
            print(f"  Tahmin Sayısı: {metrics['count']}")
        else:
            print(f"\n{model_type}: veri yok (n={metrics['count']})")

    detail = calculate_model_weights_detail(ticker)
    print(f"\n[*] {ticker} için önerilen ağırlıklar ({detail['source']}, n={detail['n']}):")
    print(f"  ARIMA: {detail['arima']:.2%}")
    print(f"  LSTM: {detail['lstm']:.2%}")

    best_model, best_weight = get_best_model_for_ticker(ticker)
    print(f"\n[*] {ticker} için en iyi model: {best_model}: {best_weight}")
    print("\n[+] Test tamamlandı!")
