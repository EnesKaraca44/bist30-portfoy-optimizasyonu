@echo off
REM ==============================================
REM BIST 30 Haftalik Tahmin Otomasyonu
REM Her Cuma 19:30'da Windows Gorev Zamanlayici tarafindan calistirilir
REM Once veritabani yedegi alinir (scripts\backup_db.py), sonra tahminler calisir.
REM Linux/cron esdegeri: run_weekly_forecast.sh
REM ==============================================

cd /d "%~dp0"
REM Turkce karakterler log dosyasinda bozulmasin
set PYTHONIOENCODING=utf-8
set PYTHONUTF8=1

echo [%date% %time%] Haftalik tahmin basladi..

REM --- 1) Veritabani yedegi (BACKUP_DIR / BACKUP_KEEP ortam degiskenleri ile ayarlanir) ---
echo Veritabani yedegi aliniyor...
python scripts\backup_db.py --quiet
set BACKUP_RC=%ERRORLEVEL%
if %BACKUP_RC% EQU 0 (
    echo [%date% %time%] Yedek alindi. >> weekly_forecast_log.txt
) else (
    REM Yedek hatasi tahminleri durdurmaz; ama loga yazilir ve kontrol edilmelidir.
    echo [%date% %time%] UYARI: Veritabani yedegi alinamadi. Kodu: %BACKUP_RC%
    echo [%date% %time%] UYARI: Veritabani yedegi alinamadi. Kodu: %BACKUP_RC% >> weekly_forecast_log.txt
)

REM --- 2) Haftalik tahminler ---
echo Tahminler basliyor...
python weekly_forecast.py
set FORECAST_RC=%ERRORLEVEL%

if %FORECAST_RC% EQU 0 (
    echo.
    echo [%date% %time%] BASARILI: Haftalik tahminler tamamlandi.
    echo [%date% %time%] BASARILI: Haftalik tahminler tamamlandi. >> weekly_forecast_log.txt
) else (
    echo.
    echo [%date% %time%] HATA: Tahmin islemi sirasinda bir hata olustu. Hata Kodu: %FORECAST_RC%
    echo [%date% %time%] HATA: Tahmin islemi basarisiz oldu. Kodu: %FORECAST_RC% >> weekly_forecast_log.txt
)

echo. >> weekly_forecast_log.txt
exit /b %FORECAST_RC%
