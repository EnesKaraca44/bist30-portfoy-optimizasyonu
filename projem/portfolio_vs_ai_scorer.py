"""Haftalık kullanıcı vs AI liderlik tablosu skorlaması."""
import json
import sqlite3
import time
import warnings
from datetime import datetime, timedelta

import pandas as pd
import yfinance as yf

warnings.filterwarnings("ignore")

from config import DB_PATH as DB_NAME, BIST30_TICKERS


def compute_weighted_return(weights, actual_returns):
    """
    Ağırlıklı portföy getirisi hesapla.

    Args:
        weights: {ticker: weight} — ağırlıklar 0-1 arası (toplam ~1)
        actual_returns: pd.Series — ticker -> dönem getirisi (ondalık)

    Returns:
        float: Portföy getirisi
    """
    total = 0.0
    for ticker, weight in (weights or {}).items():
        key = str(ticker)
        if key in actual_returns.index:
            total += float(actual_returns[key]) * float(weight)
    return float(total)


FETCH_RETRIES = 3
FETCH_RETRY_SLEEP = 2  # saniye (deneme sayisi ile carpilir)
# Baslangic gunu tatil/hafta sonu ise onceki son kapanisi bulabilmek icin tampon (gun)
FETCH_BUFFER_DAYS = 10


def _extract_close_prices(data, tickers):
    """yf.download ciktisindan Close fiyat tablosunu (kolon=ticker) cikar."""
    if data is None or data.empty:
        return None
    if isinstance(data.columns, pd.MultiIndex):
        for level in range(data.columns.nlevels):
            if "Close" in data.columns.get_level_values(level):
                prices = data.xs("Close", axis=1, level=level)
                break
        else:
            return None
    elif "Close" in data.columns:
        prices = data[["Close"]]
        if len(tickers) == 1:
            prices.columns = [tickers[0]]
    else:
        return None
    if isinstance(prices, pd.Series):
        prices = prices.to_frame()
    prices = prices.dropna(how="all")
    if getattr(prices.index, "tz", None) is not None:
        prices.index = prices.index.tz_localize(None)
    return prices.sort_index() if not prices.empty else None


def _download_close_prices(tickers, start_str, end_str, retries=FETCH_RETRIES):
    """Close fiyatlarini tekrar denemeli indir. Basarisizsa None."""
    last_err = "bos veri"
    for attempt in range(1, retries + 1):
        try:
            data = yf.download(tickers, start=start_str, end=end_str, progress=False)
            prices = _extract_close_prices(data, tickers)
            if prices is not None:
                return prices
            last_err = "bos veri"
        except Exception as e:
            last_err = f"{type(e).__name__}: {e}"
        print(f"[!] Fiyat indirme denemesi {attempt}/{retries} basarisiz ({last_err})")
        if attempt < retries:
            time.sleep(FETCH_RETRY_SLEEP * attempt)
    return None


def fetch_weekly_actual_returns(end_date=None, lookback_days=7):
    """
    BIST30 için haftalık gerçekleşen getirileri indirir.

    Getiri = (bitis gunu veya oncesindeki son kapanis) / (baslangic gunu veya
    oncesindeki son kapanis) - 1. Tatil/hafta sonu ya da henuz olusmamis bar
    durumunda son mevcut kapanis kullanilir.

    Returns:
        pd.Series veya None
    """
    today = pd.Timestamp(datetime.today()).normalize()
    end_date = pd.Timestamp(end_date or datetime.today()).tz_localize(None).normalize()
    if end_date > today:
        print(f"[!] Bitis tarihi ({end_date.date()}) gelecekte; bugun ({today.date()}) kullaniliyor.")
        end_date = today
    start_date = end_date - timedelta(days=lookback_days)
    # yfinance 'end' parametresini haric tutar: bitis gununu dahil etmek icin +1 gun
    fetch_start = (start_date - timedelta(days=FETCH_BUFFER_DAYS)).strftime("%Y-%m-%d")
    fetch_end = (end_date + timedelta(days=1)).strftime("%Y-%m-%d")

    prices = _download_close_prices(BIST30_TICKERS, fetch_start, fetch_end)
    if prices is None:
        print(f"[-] Fiyat verisi {FETCH_RETRIES} denemede alinamadi ({fetch_start} - {fetch_end}).")
        return None

    prices = prices.ffill()
    base_rows = prices[prices.index <= start_date]
    end_rows = prices[prices.index <= end_date]
    if end_rows.empty:
        print("[-] Bitis tarihine kadar kapanis fiyati yok.")
        return None
    if base_rows.empty:
        base_rows = prices.iloc[:1]
        print(f"[!] {start_date.date()} oncesi kapanis yok; ilk mevcut kapanis "
              f"({base_rows.index[-1].date()}) baz alindi.")

    base_px = base_rows.iloc[-1]
    end_px = end_rows.iloc[-1]
    base_day, end_day = base_rows.index[-1], end_rows.index[-1]
    if end_day <= base_day:
        print(f"[-] Donem icinde islem gunu yok ({base_day.date()} - {end_day.date()}).")
        return None
    if end_day.date() < end_date.date():
        print(f"[*] {end_date.date()} icin kapanis yok (tatil/hafta sonu/henuz olusmadi); "
              f"son mevcut kapanis ({end_day.date()}) kullanildi.")

    returns = ((end_px - base_px) / base_px).replace([float("inf"), float("-inf")], float("nan")).dropna()
    missing = sorted(set(BIST30_TICKERS) - set(returns.index))
    if missing:
        print(f"[!] {len(missing)} hisse icin fiyat yok, skorlamada atlandi: {', '.join(missing)}")
    if returns.empty:
        return None
    intraday_note = " (bugunun fiyati gun ici olabilir)" if end_day.date() == datetime.today().date() else ""
    print(f"[+] Gerceklesen getiriler: {base_day.date()} -> {end_day.date()} "
          f"({len(returns)} hisse){intraday_note}")
    return returns.astype(float)


def get_ai_benchmark_return(conn, actual_returns):
    """beklenen_getiriler tablosundan 12 aylik vade top-5 esit agirlikli AI getirisi."""
    c = conn.cursor()
    try:
        c.execute(
            """
            SELECT ticker FROM beklenen_getiriler
            WHERE horizon_ay = 12
            ORDER BY tahmini_yillik_getiri DESC
            LIMIT 5
            """
        )
        ai_picks = [row[0] for row in c.fetchall()]
    except sqlite3.OperationalError:
        # Eski sema: horizon_ay kolonu yok -> asagidaki vade filtresiz sorguya dus
        ai_picks = []
    if not ai_picks:
        c.execute(
            "SELECT ticker FROM beklenen_getiriler ORDER BY tahmini_yillik_getiri DESC LIMIT 5"
        )
        ai_picks = [row[0] for row in c.fetchall()]
    if not ai_picks:
        return 0.0, []

    weight = 1.0 / len(ai_picks)
    ai_return = sum(
        float(actual_returns[ticker]) * weight
        for ticker in ai_picks
        if ticker in actual_returns.index
    )
    return float(ai_return), ai_picks


def run_leaderboard_scoring(end_date=None, conn=None, actual_returns=None):
    """
    Kullanıcı portföylerini AI benchmark ile karşılaştırır, leaderboard'a yazar.

    Returns:
        dict: success, users_scored, ai_return, week_start, week_end, message
    """
    print("[*] Kullanici vs AI Liderlik Tablosu Hesaplaniyor...")

    end_date = end_date or datetime.today()
    start_date = end_date - timedelta(days=7)
    start_str = start_date.strftime("%Y-%m-%d")
    end_str = end_date.strftime("%Y-%m-%d")

    if actual_returns is None:
        print(f"[*] Fiyatlar cekiliyor ({start_str} - {end_str})...")
        actual_returns = fetch_weekly_actual_returns(end_date=end_date)

    if actual_returns is None or len(actual_returns) == 0:
        msg = "Borsa fiyat verisi alinamadi; liderlik tablosu atlandi."
        print(f"[-] {msg}")
        return {"success": False, "users_scored": 0, "ai_return": None, "message": msg}

    own_conn = conn is None
    if own_conn:
        conn = sqlite3.connect(DB_NAME)

    try:
        ai_return, ai_picks = get_ai_benchmark_return(conn, actual_returns)
        print(f"[+] AI (Top-5 esit agirlik) Getirisi: %{ai_return * 100:.2f}")

        c = conn.cursor()
        c.execute("SELECT id, user_id, weights_json FROM user_portfolios")
        user_portfolios = c.fetchall()

        if not user_portfolios:
            msg = "Kayitli kullanici portfoyu yok; liderlik tablosu atlandi."
            print(f"[-] {msg}")
            return {
                "success": True,
                "users_scored": 0,
                "ai_return": ai_return,
                "week_start": start_str,
                "week_end": end_str,
                "message": msg,
            }

        c.execute("DELETE FROM leaderboard WHERE week_end_date = ?", (end_str,))

        scored = 0
        for portfolio_id, user_id, weights_json in user_portfolios:
            try:
                weights = json.loads(weights_json)
                user_return = compute_weighted_return(weights, actual_returns)
                is_winner = 1 if user_return > ai_return else 0
                c.execute(
                    """
                    INSERT INTO leaderboard
                    (user_id, week_start_date, week_end_date, user_return, ai_return, is_winner)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (user_id, start_str, end_str, user_return, ai_return, is_winner),
                )
                scored += 1
                status = "KAZANDI" if is_winner else "KAYBETTI"
                print(f"   [+] User {user_id}: %{user_return * 100:.2f} -> {status}")
            except Exception as e:
                print(f"   [-] User {user_id} hata: {e}")

        conn.commit()
        print(f"[+] Liderlik tablosu guncellendi ({scored} kullanici).")
        return {
            "success": True,
            "users_scored": scored,
            "ai_return": ai_return,
            "ai_picks": ai_picks,
            "week_start": start_str,
            "week_end": end_str,
            "message": f"{scored} kullanici skorlandi.",
        }
    finally:
        if own_conn:
            conn.close()


# Geriye dönük uyumluluk
calculate_weekly_scorer = run_leaderboard_scoring


if __name__ == "__main__":
    run_leaderboard_scoring()
