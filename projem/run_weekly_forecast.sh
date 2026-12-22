#!/bin/sh
# ==============================================
# BIST 30 Haftalik Tahmin Otomasyonu (Linux / cron / Docker)
# run_weekly_forecast.bat'in esdegeri: once veritabani yedegi, sonra tahminler.
#
# Ornek crontab (her Cuma 19:30, Europe/Istanbul saatiyle calisan sunucuda):
#   30 19 * * 5 /bin/sh /opt/bist30/projem/run_weekly_forecast.sh >> /opt/bist30/projem/logs/cron.log 2>&1
#
# Ortam: PYTHON (varsayilan python3, yoksa python), BACKUP_DIR, BACKUP_KEEP, MPT_DB_PATH
# Cikis kodu: weekly_forecast.py'nin cikis kodu (yedek hatasi tahmini durdurmaz, loglanir).
# ==============================================
set -u

cd "$(dirname "$0")" || exit 1

export PYTHONIOENCODING=utf-8
export PYTHONUTF8=1

if [ -z "${PYTHON:-}" ]; then
    if command -v python3 >/dev/null 2>&1; then
        PYTHON=python3
    else
        PYTHON=python
    fi
fi

LOG_FILE="${WEEKLY_LOG_FILE:-weekly_forecast_log.txt}"

now() {
    date '+%Y-%m-%d %H:%M:%S'
}

log() {
    echo "[$(now)] $*"
    echo "[$(now)] $*" >> "$LOG_FILE"
}

echo "[$(now)] Haftalik tahmin basladi.."

# --- 1) Veritabani yedegi ---
echo "Veritabani yedegi aliniyor..."
"$PYTHON" scripts/backup_db.py --quiet
BACKUP_RC=$?
if [ "$BACKUP_RC" -eq 0 ]; then
    echo "[$(now)] Yedek alindi." >> "$LOG_FILE"
else
    log "UYARI: Veritabani yedegi alinamadi. Kodu: $BACKUP_RC"
fi

# --- 2) Haftalik tahminler ---
echo "Tahminler basliyor..."
"$PYTHON" weekly_forecast.py
FORECAST_RC=$?

if [ "$FORECAST_RC" -eq 0 ]; then
    log "BASARILI: Haftalik tahminler tamamlandi."
else
    log "HATA: Tahmin islemi basarisiz oldu. Kodu: $FORECAST_RC"
fi

echo "" >> "$LOG_FILE"
exit "$FORECAST_RC"
