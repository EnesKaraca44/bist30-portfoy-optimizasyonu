"""GitHub Actions model islerini calistirir ve piyasa verisini paketler.

    python scripts/run_market_jobs.py --db $RUNNER_TEMP/work.db --job auto --out ../market-data

--job:
  auto     her calismada haftalik tahmin; Istanbul saatine gore ayin son Cumasi ise
           ek olarak aylik beklenen getiriler (1/3/6/12 ay) [zamanlanmis calisma]
  weekly   yalnizca haftalik tahmin (weekly_forecast.run_weekly_forecast_job, LSTM acik)
  monthly  yalnizca aylik beklenen getiriler (batch_job.run_bist30_ml_batch)
  both     ikisi birden

Adimlar:
  1. --db (calisma kopyasi; tahmin-verisi dalindaki tahmin_verisi.db'den kopyalanir)
     MPT_DB_PATH olarak ayarlanir, ardindan isler calistirilir. Kullanici verisi yoktur;
     liderlik tablosu atlanir (MPT_SKIP_LEADERBOARD=1, uygulama tarafinda hesaplanir).
  2. Her isin GERCEKTEN veri urettigi kontrol edilir (yfinance GitHub IP'lerinden
     bazen bos doner): haftalik icin bugunun tarihli en az --min-tickers hisse tahmini,
     aylik icin en az --min-tickers hissede guncellenmis beklenen getiri.
  3. Basarili isler varsa --out klasorune tahmin_verisi.db (yalnizca piyasa tablolari +
     market_meta) ve durum.json yazilir. Veri icerigi degismediyse dosyalara dokunulmaz.

Cikis kodlari:
  0  tum istenen isler basarili, cikti yazildi (veya icerik degismedi)
  1  hicbir is basarili olmadi / dogrulama hatasi — cikti YAZILMADI
  2  kullanim hatasi (DB yok vb.)
  3  kismi basari: en az bir is basarili ve cikti yazildi, ama bir is basarisiz
"""
import argparse
import os
import shutil
import sqlite3
import sys
import tempfile
import time
import traceback
from datetime import datetime

try:  # projem/ kokunu sys.path'e ekler (dogrudan calistirma veya 'from scripts import ...')
    import scripts._bootstrap  # noqa: F401
except ImportError:
    import _bootstrap  # noqa: F401

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2
EXIT_PARTIAL = 3

JOB_CHOICES = ("auto", "weekly", "monthly", "both")
DEFAULT_MIN_TICKERS = 15  # BIST30'un yarisi: daha azi "veri indirilemedi" sayilir


def select_jobs(job, today):
    """(haftalik_calissin_mi, aylik_calissin_mi)"""
    from market_data import is_last_friday_of_month

    if job == "weekly":
        return True, False
    if job == "monthly":
        return False, True
    if job == "both":
        return True, True
    if job == "auto":
        return True, is_last_friday_of_month(today)
    raise ValueError(f"Gecersiz --job: {job!r}")


def last_job_label(weekly_ok, monthly_ok):
    if weekly_ok and monthly_ok:
        return "weekly+monthly"
    if weekly_ok:
        return "weekly"
    if monthly_ok:
        return "monthly"
    return None


def default_run_url():
    server = os.environ.get("GITHUB_SERVER_URL")
    repo = os.environ.get("GITHUB_REPOSITORY")
    run_id = os.environ.get("GITHUB_RUN_ID")
    if server and repo and run_id:
        return f"{server}/{repo}/actions/runs/{run_id}"
    return None


# ---------------------------------------------------------------------------
# DB anlik goruntuleri (islerin veri uretip uretmedigini anlamak icin)
# ---------------------------------------------------------------------------

def _scalar(conn, sql, params=()):
    try:
        row = conn.execute(sql, params).fetchone()
    except sqlite3.OperationalError:  # tablo/kolon yok
        return None
    return row[0] if row else None


def snapshot(db_path):
    conn = sqlite3.connect(db_path, timeout=30.0)
    try:
        return {
            "tahminler": _scalar(conn, "SELECT COUNT(*) FROM tahminler") or 0,
            "portfoy_performans": _scalar(conn, "SELECT COUNT(*) FROM portfoy_performans") or 0,
            "beklenen_getiriler": _scalar(conn, "SELECT COUNT(*) FROM beklenen_getiriler") or 0,
            "monthly_max": _scalar(conn, "SELECT MAX(son_guncelleme) FROM beklenen_getiriler"),
        }
    finally:
        conn.close()


def weekly_rows_for(db_path, day_str):
    conn = sqlite3.connect(db_path, timeout=30.0)
    try:
        tickers = _scalar(
            conn,
            "SELECT COUNT(DISTINCT ticker) FROM tahminler WHERE substr(tahmin_tarihi, 1, 10) = ?",
            (day_str,),
        ) or 0
        portfolio = _scalar(
            conn,
            "SELECT COUNT(*) FROM portfoy_performans WHERE substr(tahmin_tarihi, 1, 10) = ?",
            (day_str,),
        ) or 0
        return tickers, portfolio
    finally:
        conn.close()


def monthly_tickers_updated_since(db_path, previous_max):
    conn = sqlite3.connect(db_path, timeout=30.0)
    try:
        if previous_max is None:
            return _scalar(conn, "SELECT COUNT(DISTINCT ticker) FROM beklenen_getiriler") or 0
        return _scalar(
            conn,
            "SELECT COUNT(DISTINCT ticker) FROM beklenen_getiriler WHERE son_guncelleme > ?",
            (previous_max,),
        ) or 0
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Isler
# ---------------------------------------------------------------------------

def _default_weekly():
    import weekly_forecast

    return weekly_forecast.run_weekly_forecast_job(use_lstm=True)


def _default_monthly():
    import batch_job

    return batch_job.run_bist30_ml_batch()


def run_weekly(db_path, min_tickers, weekly_fn=None):
    """Haftalik isi calistir; (ok, mesaj, uyarilar)."""
    weekly_fn = weekly_fn or _default_weekly
    warnings = []
    try:
        forecasts = weekly_fn()
    except Exception as e:
        traceback.print_exc()
        return False, f"haftalik is hata verdi: {e}", warnings
    today_str = datetime.now().strftime("%Y-%m-%d")  # save_weekly_forecasts ile ayni saat dilimi
    tickers, portfolio = weekly_rows_for(db_path, today_str)
    if not forecasts:
        return False, "haftalik is hic tahmin uretmedi (veri indirilemedi mi?)", warnings
    if tickers < min_tickers:
        return False, (
            f"haftalik is yalnizca {tickers} hisse icin {today_str} tarihli tahmin kaydetti "
            f"(en az {min_tickers} gerekli)"
        ), warnings
    if portfolio == 0:
        warnings.append(f"{today_str} icin portfoy tahmini (portfoy_performans) kaydedilmedi")
    return True, f"haftalik tahmin: {tickers} hisse, tarih {today_str}", warnings


def run_monthly(db_path, min_tickers, monthly_fn=None):
    """Aylik isi calistir; (ok, mesaj, uyarilar)."""
    monthly_fn = monthly_fn or _default_monthly
    before = snapshot(db_path)["monthly_max"]
    try:
        monthly_fn()
    except Exception as e:
        traceback.print_exc()
        return False, f"aylik is hata verdi: {e}", []
    updated = monthly_tickers_updated_since(db_path, before)
    if updated < min_tickers:
        return False, (
            f"aylik is yalnizca {updated} hisse icin beklenen getiri guncelledi "
            f"(en az {min_tickers} gerekli)"
        ), []
    return True, f"aylik beklenen getiriler: {updated} hisse guncellendi", []


# ---------------------------------------------------------------------------
# Paketleme
# ---------------------------------------------------------------------------

def package_output(db_path, out_dir, last_job, run_url, before_counts):
    """
    Piyasa DB'sini disa aktar, dogrula, --out'a yaz. (status, degisti_mi) dondurur.
    Icerik onceki tahmin_verisi.db ile aynıysa dosyalara dokunulmaz.
    """
    import market_data as md

    meta = md.collect_market_meta(db_path, last_job, run_url=run_url)
    with tempfile.TemporaryDirectory(prefix="market_export_") as tmp:
        tmp_db = os.path.join(tmp, md.MARKET_DB_FILENAME)
        counts = md.export_market_db(db_path, tmp_db, meta)
        md.validate_market_db(tmp_db)
        for table in ("tahminler", "portfoy_performans"):
            if counts.get(table, 0) < before_counts.get(table, 0):
                raise md.MarketDataError(
                    f"{table} satir sayisi azaldi ({before_counts[table]} -> {counts[table]}); yayinlanmadi"
                )
        if counts.get("tahminler", 0) == 0:
            raise md.MarketDataError("tahminler tablosu bos; yayinlanmadi")

        out_db = os.path.join(out_dir, md.MARKET_DB_FILENAME)
        out_status = os.path.join(out_dir, md.STATUS_FILENAME)
        if os.path.isfile(out_db) and os.path.isfile(out_status):
            try:
                if md.market_content_digest(out_db) == md.market_content_digest(tmp_db):
                    print("[*] Piyasa verisi degismedi; tahmin_verisi.db/durum.json guncellenmedi.")
                    import json

                    with open(out_status, encoding="utf-8") as f:
                        return json.load(f), False
            except md.MarketDataError as e:
                print(f"[!] Onceki tahmin_verisi.db okunamadi ({e}); uzerine yazilacak.")

        os.makedirs(out_dir, exist_ok=True)
        tmp_target = out_db + ".new"
        shutil.copyfile(tmp_db, tmp_target)
        os.replace(tmp_target, out_db)
    status = md.write_status(out_dir, out_db, meta)
    md.verify_status(out_status, out_db)
    return status, True


def write_step_summary(lines):
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    try:
        with open(path, "a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
    except OSError as e:
        print(f"[!] Step summary yazilamadi: {e}")


def _summary_lines(job, results, status, changed, exit_code, duration):
    icon = {EXIT_OK: "✅", EXIT_PARTIAL: "⚠️", EXIT_FAILED: "❌"}.get(exit_code, "❌")
    lines = [f"## {icon} Model isleri ({job})", ""]
    for name, (ok, msg, warns) in results.items():
        lines.append(f"- **{name}**: {'basarili' if ok else 'BASARISIZ'} — {msg}")
        for w in warns:
            lines.append(f"  - uyari: {w}")
    if status:
        lines += [
            "",
            "| Alan | Deger |",
            "|---|---|",
            f"| last_job | {status.get('last_job')} |",
            f"| weekly_forecast_date | {status.get('weekly_forecast_date')} |",
            f"| monthly_updated_at | {status.get('monthly_updated_at')} |",
        ]
        for t, n in (status.get("counts") or {}).items():
            lines.append(f"| {t} | {n} |")
        lines.append(f"| yayin | {'yeni veri' if changed else 'degisiklik yok'} |")
    lines.append("")
    lines.append(f"Sure: {duration:.0f} sn")
    return lines


def main(argv=None, weekly_fn=None, monthly_fn=None, today=None):
    parser = argparse.ArgumentParser(description="GitHub Actions model isleri (piyasa verisi)")
    parser.add_argument("--db", default=os.environ.get("MPT_DB_PATH"),
                        help="Calisma DB'si (varsayilan: MPT_DB_PATH)")
    parser.add_argument("--job", choices=JOB_CHOICES, default="auto")
    parser.add_argument("--out", required=True, help="tahmin_verisi.db + durum.json klasoru")
    parser.add_argument("--run-url", default=None, help="Varsayilan: GitHub Actions calisma linki")
    parser.add_argument("--min-tickers", type=int, default=DEFAULT_MIN_TICKERS)
    args = parser.parse_args(argv)

    if not args.db:
        print("[-] --db verilmedi (veya MPT_DB_PATH ayarli degil)", file=sys.stderr)
        return EXIT_USAGE
    db_path = os.path.abspath(args.db)
    if not os.path.isfile(db_path):
        print(f"[-] Calisma DB'si bulunamadi: {db_path}", file=sys.stderr)
        return EXIT_USAGE

    # config modulu DB yolunu import aninda okur: projeyi import etmeden ONCE ayarla
    loaded_config = sys.modules.get("config")
    injected = weekly_fn is not None or monthly_fn is not None  # testler
    if (loaded_config is not None and not injected
            and os.path.normcase(os.path.abspath(loaded_config.DB_PATH)) != os.path.normcase(db_path)):
        print(f"[-] config zaten baska bir DB ile yuklenmis: {loaded_config.DB_PATH}", file=sys.stderr)
        return EXIT_USAGE
    os.environ["MPT_DB_PATH"] = db_path
    os.environ.setdefault("MPT_SKIP_LEADERBOARD", "1")
    os.environ.setdefault("MPLBACKEND", "Agg")

    import market_data as md

    today = today or md.istanbul_today()
    run_w, run_m = select_jobs(args.job, today)
    print("=" * 60)
    print(f"[*] Model isleri: job={args.job} | Istanbul tarihi={today} "
          f"(ayin son Cumasi={md.is_last_friday_of_month(today)}) | "
          f"haftalik={'evet' if run_w else 'hayir'} aylik={'evet' if run_m else 'hayir'}")
    print(f"[*] DB: {db_path}")
    print("=" * 60)

    started = time.time()
    before = snapshot(db_path)
    print(f"[*] Baslangic satir sayilari: tahminler={before['tahminler']} "
          f"portfoy_performans={before['portfoy_performans']} beklenen_getiriler={before['beklenen_getiriler']}")

    results = {}
    if run_w:
        t0 = time.time()
        results["haftalik"] = run_weekly(db_path, args.min_tickers, weekly_fn)
        print(f"[{'+' if results['haftalik'][0] else '-'}] {results['haftalik'][1]} ({time.time() - t0:.0f} sn)")
    if run_m:
        t0 = time.time()
        results["aylik"] = run_monthly(db_path, args.min_tickers, monthly_fn)
        print(f"[{'+' if results['aylik'][0] else '-'}] {results['aylik'][1]} ({time.time() - t0:.0f} sn)")
    for _name, (_ok, _msg, warns) in results.items():
        for w in warns:
            print(f"[!] UYARI: {w}")

    weekly_ok = results.get("haftalik", (False,))[0]
    monthly_ok = results.get("aylik", (False,))[0]
    label = last_job_label(weekly_ok, monthly_ok)
    all_ok = all(r[0] for r in results.values())

    status, changed = None, False
    if label is None:
        exit_code = EXIT_FAILED
        print("[-] Hicbir is basarili olmadi; piyasa verisi YAYINLANMAYACAK.")
    else:
        try:
            status, changed = package_output(
                db_path, os.path.abspath(args.out), label, args.run_url or default_run_url(), before,
            )
            exit_code = EXIT_OK if all_ok else EXIT_PARTIAL
            c = status["counts"]
            print(f"[+] Piyasa verisi hazir ({label}): tahminler={c['tahminler']} "
                  f"portfoy_performans={c['portfoy_performans']} beklenen_getiriler={c['beklenen_getiriler']} "
                  f"| haftalik tarih={status['weekly_forecast_date']} | "
                  f"{'yeni veri' if changed else 'degisiklik yok'}")
        except Exception as e:
            traceback.print_exc()
            print(f"[-] Paketleme/dogrulama basarisiz: {e}; piyasa verisi YAYINLANMAYACAK.")
            exit_code = EXIT_FAILED
            status = None
    if exit_code == EXIT_PARTIAL:
        print("[!] Kismi basari: basarili islerin verisi yazildi, basarisiz is(ler) icin calismayi kontrol edin.")

    duration = time.time() - started
    write_step_summary(_summary_lines(args.job, results, status, changed, exit_code, duration))
    print(f"[*] Toplam sure: {duration:.0f} sn | cikis kodu: {exit_code}")
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
