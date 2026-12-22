# syntax=docker/dockerfile:1
# BIST30 Portföy uygulaması — üretim imajı
#
#   docker build -t bist30-mpt .                       # TensorFlow'suz (LSTM yerine ARIMA)
#   docker build -t bist30-mpt --build-arg WITH_TF=1 . # TensorFlow ile (LSTM, ~1.5 GB daha büyük)
#   docker run -d -p 8000:8000 -v mpt_data:/data --env-file projem/.env bist30-mpt
#
# Derleme bağlamı depo köküdür: kod projem/ altında, kayıtlı LSTM modelleri lstm_models/ altında
# (config.LSTM_MODELS_DIR = <proje kökü>/lstm_models). Veritabanı, yedekler ve loglar /data
# biriminde tutulur; imaja hiçbir veritabanı veya gizli anahtar kopyalanmaz (.dockerignore).

FROM python:3.11-slim

ARG WITH_TF=0

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONIOENCODING=utf-8 \
    PYTHONUTF8=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    MPLBACKEND=Agg \
    TZ=Europe/Istanbul

WORKDIR /app

# Bağımlılıklar (önce yalnızca requirements: kod değişince bu katman önbellekten gelir)
COPY projem/requirements.txt /tmp/requirements.txt
RUN set -eux; \
    if [ "$WITH_TF" = "1" ]; then \
        cp /tmp/requirements.txt /tmp/req-install.txt; \
    else \
        grep -v -i '^tensorflow' /tmp/requirements.txt > /tmp/req-install.txt; \
    fi; \
    pip install --upgrade pip; \
    pip install -r /tmp/req-install.txt; \
    rm -f /tmp/requirements.txt /tmp/req-install.txt

# Root olmayan kullanıcı + kalıcı veri dizini
RUN set -eux; \
    groupadd --system --gid 10001 app; \
    useradd --system --uid 10001 --gid app --home-dir /app --no-create-home --shell /usr/sbin/nologin app; \
    mkdir -p /data/logs /data/backups; \
    chown -R app:app /data

# LSTM modelleri (haftalık iş yeniden eğitip yazabildiği için app kullanıcısına ait)
COPY --chown=app:app lstm_models/ /app/lstm_models/
# Uygulama kodu (root'a ait, salt-okunur)
COPY projem/ /app/projem/
# Windows'ta CRLF ile checkout edilmiş olabilir
RUN sed -i 's/\r$//' /app/projem/run_weekly_forecast.sh && chmod 0755 /app/projem/run_weekly_forecast.sh

ENV MPT_DB_PATH=/data/mpt_veritabani.db \
    SECRET_KEY_FILE=/data/.secret_key \
    MPT_LEGACY_DB_PATH=/data/legacy_yok.db \
    LOG_DIR=/data/logs \
    BACKUP_DIR=/data/backups \
    WEEKLY_LOG_FILE=/data/logs/weekly_forecast_log.txt \
    HOST=0.0.0.0 \
    PORT=8000 \
    WAITRESS_THREADS=8

WORKDIR /app/projem
USER app
VOLUME ["/data"]
EXPOSE 8000

# Hafif sağlık kontrolü: GET /healthz (uygulama + DB erişimi). slim imajda curl yok.
HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 \
    CMD python -c "import os,sys,urllib.request; r=urllib.request.urlopen('http://127.0.0.1:%s/healthz' % os.environ.get('PORT','8000'), timeout=4); sys.exit(0 if r.status==200 else 1)" || exit 1

CMD ["python", "wsgi.py"]
