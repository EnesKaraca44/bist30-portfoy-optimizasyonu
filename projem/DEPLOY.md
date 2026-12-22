# Dağıtım (Deploy) Rehberi

Bu belge BIST30 Portföy uygulamasının üretim ortamında çalıştırılmasını anlatır:
ortam değişkenleri, Windows (waitress + Görev Zamanlayıcı), Linux ve Docker kurulumu,
yedekleme / geri yükleme.

> Geliştirme için `python app.py` (Flask geliştirme sunucusu) kullanılmaya devam eder.
> Üretimde **her zaman** `python wsgi.py` (waitress) kullanın; geliştirme sunucusu
> güvenli ve performanslı değildir.

---

## 1. Ortam değişkenleri

Değişkenler işletim sistemi ortamından veya `projem/.env` dosyasından okunur
(`.env` git'e girmez; Docker'da `env_file` ile verilir). **Gizli değerleri asla
koda veya git'e yazmayın.**

| Değişken | Varsayılan | Açıklama |
|---|---|---|
| `SECRET_KEY` | `projem/.secret_key` dosyası | Oturum imzalama anahtarı. Üretimde **mutlaka** ayarlayın (en az 32 rastgele karakter: `python -c "import secrets; print(secrets.token_hex(32))"`). Ayarlanmazsa anahtar `SECRET_KEY_FILE` dosyasında üretilir (Docker'da `/data/.secret_key`, kalıcı birimde). |
| `SECRET_KEY_FILE` | `projem/.secret_key` | `SECRET_KEY` yoksa anahtarın okunup/üretildiği dosya. |
| `LSTM_MODELS_DIR` | `<proje kökü>/lstm_models` | LSTM model klasörü (yeniden eğitilen modeller için kalıcı birim verilebilir). |
| `MAIL_LOG_BODY` | `0` | SMTP yokken e-posta içeriğini (bağlantılar dahil) loga yazar. Yalnızca geliştirmede açın. |
| `MPT_DB_PATH` | `<proje kökü>/mpt_veritabani.db` | SQLite veritabanı yolu. Docker'da `/data/mpt_veritabani.db`. |
| `MPT_LEGACY_DB_PATH` | `projem/mpt_veritabani.db` | Eski DB'den tek seferlik taşıma kaynağı (salt-okunur). Docker'da var olmayan bir yol. |
| `EVDS_API_KEY` | — | TCMB EVDS politika faizi API anahtarı (yoksa sabit faiz kullanılır). |
| `SMTP_HOST` | — | E-posta sunucusu. Ayarlı değilse e-postalar gönderilmez, yalnızca loga yazılır (dev modu). |
| `SMTP_PORT` | `587` | SMTP portu. |
| `SMTP_USER` / `SMTP_PASSWORD` | — | SMTP kimlik bilgileri. |
| `SMTP_FROM` | `SMTP_USER` | Gönderen adresi. |
| `SMTP_USE_TLS` | `1` | STARTTLS kullan. |
| `SMTP_TIMEOUT` | `10` | SMTP zaman aşımı (sn). |
| `APP_BASE_URL` | istek adresi | E-postalardaki bağlantıların kök adresi (ör. `https://borsa.ornek.com`). Proxy arkasında mutlaka ayarlayın. |
| `REQUIRE_EMAIL_VERIFICATION` | `0` | `1` ise e-postasını doğrulamamış kullanıcı giriş yapamaz (SMTP gerekir). |
| `SUBSCRIPTION_EXPIRE_CHECK_MINUTES` | `5` | Süresi dolan Premium üyeliklerin en sık kontrol aralığı (dakika). |
| `CONTACT_EMAIL` | yer tutucu | KVKK / iletişim sayfalarındaki e-posta. |
| `DATA_CONTROLLER_NAME` | yer tutucu | KVKK aydınlatma metnindeki veri sorumlusu unvanı. |
| `DATA_CONTROLLER_ADDRESS` | — | (Opsiyonel) veri sorumlusu adresi. |
| `TRUST_PROXY` | — (kapalı) | Uygulamanın önündeki reverse proxy sayısı (nginx, Caddy, IIS ARR → genelde `1`). `X-Forwarded-For/Proto/Host` başlıkları werkzeug ProxyFix ile işlenir; hız sınırlama ve loglar gerçek istemci IP'sini görür. **Proxy yokken ayarlamayın** (istemci IP'sini taklit edebilir). |
| `SESSION_COOKIE_SECURE` | `0` | `1` ise oturum ve "beni hatırla" çerezleri yalnızca HTTPS üzerinden gönderilir. HTTPS ile yayındaysanız açın. |
| `RATE_LIMIT_BACKEND` | `memory` | `memory`: süreç içi sayaç (tek süreç için yeterli). `sqlite`: sayaçlar SQLite'ta tutulur, birden fazla süreç/konteyner aynı sınırı paylaşır. |
| `RATE_LIMIT_DB` | uygulama DB'si | `sqlite` arka ucunda kullanılacak dosya (verilmezse uygulama DB'sindeki `rate_limit_hits` tablosu). |
| `LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR`. |
| `LOG_DIR` | `projem/logs` | Log klasörü (`app.log`, dönen dosyalar). Docker'da `/data/logs`. |
| `LOG_MAX_BYTES` / `LOG_BACKUP_COUNT` | `5242880` / `5` | Log dosyası dönme eşiği ve saklanacak eski dosya sayısı. |
| `LOG_TO_FILE` | `1` | `0` ise yalnızca konsola yazılır. |
| `LOG_FILE` | `app.log` | `LOG_DIR` içindeki log dosyasının adı. |
| `BACKUP_DIR` | `<proje kökü>/backups` | Veritabanı yedek klasörü. Docker'da `/data/backups`. |
| `BACKUP_KEEP` | `14` | Saklanacak en yeni yedek sayısı (`0` = hepsini tut). |
| `HOST` | `127.0.0.1` | waitress dinleme adresi (Docker'da `0.0.0.0`). |
| `PORT` | `8000` | waitress portu. |
| `WAITRESS_THREADS` | `8` | waitress iş parçacığı sayısı. |
| `FLASK_DEBUG` | `false` | Üretimde **kapalı** kalmalı. |

Tüm değişkenlerin yorumlu listesi: [`projem/.env.example`](.env.example) (`cp .env.example .env` ile başlayın).

Örnek `projem/.env`:

```ini
SECRET_KEY=buraya-64-karakterlik-rastgele-hex
EVDS_API_KEY=...
APP_BASE_URL=https://borsa.ornek.com
TRUST_PROXY=1
SESSION_COOKIE_SECURE=1
SMTP_HOST=smtp.ornek.com
SMTP_USER=no-reply@ornek.com
SMTP_PASSWORD=...
REQUIRE_EMAIL_VERIFICATION=1
CONTACT_EMAIL=destek@ornek.com
DATA_CONTROLLER_NAME=Örnek Teknoloji A.Ş.
```

---

## 1.1 Otomatik tahminler (GitHub Actions)

Model işleri artık **GitHub Actions**'ta çalışır: haftalık tahmin her Cuma 19:30 (TR),
aylık beklenen getiriler ayın son Cuması. İşler yalnızca piyasa verisini (kişisel veri
yok) depodaki `tahmin-verisi` dalına `tahmin_verisi.db` + `durum.json` olarak yayınlar.
Kurulum ve iş akışı ayrıntıları: [GITHUB_ACTIONS.md](GITHUB_ACTIONS.md).

Çalışan uygulama bu veriyi **kendiliğinden** çeker (`market_sync.py`):

- Açılıştan ~20 sn sonra ve ardından her `MARKET_SYNC_INTERVAL_MINUTES` (varsayılan 60)
  dakikada bir `durum.json` kontrol edilir (ETag ile; değişmediyse indirme yapılmaz).
- Yeni veri varsa DB indirilir, SHA-256 ve tablo içeriği doğrulanır, yerel DB'nin hızlı
  bir yedeği alınır (`backups/market_sync`, son 3), yalnızca piyasa tabloları birleştirilir.
- Yeni bir haftalık tahmin geldiyse **liderlik tablosu yerelde** hesaplanır (kullanıcı
  portföyleri yalnızca sizin DB'nizde bulunur).
- Durum: admin paneli → "Otomatik tahminler" kartı (ve **Şimdi senkronize et** düğmesi),
  `GET /api/market_data_status`, ana sayfadaki "Tahminler: <tarih> · GitHub Actions" rozeti
  (8 günden eski ise uyarı).
- Elle: `python scripts/sync_market_data.py` (`--force`, `--dry-run`, `--status`).

Ayarlar `.env` içinde `MARKET_SYNC_*` / `MARKET_DATA_BASE_URL` (bkz. `.env.example`).
Sunucunun `raw.githubusercontent.com` adresine HTTPS ile çıkabilmesi gerekir. Birden fazla
süreç çalışıyorsa senkronizasyon DB üzerindeki kilit sayesinde tek seferde yapılır.

> **Yerel zamanlanmış görev artık isteğe bağlıdır.** Actions kullanılıyorsa aşağıdaki
> `run_weekly_forecast.bat` / cron işini **devre dışı bırakın**; aksi halde tahmin iki kez
> üretilir (yerelde ve Actions'ta) ve liderlik tablosu iki kez hesaplanır.
> Windows: `schtasks /Change /TN "BIST30 Haftalik Tahmin" /DISABLE`

---

## 2. Sağlık kontrolü

`GET /healthz` giriş gerektirmez; veritabanını salt-okunur açıp şemayı okur.

- `200 {"status": "ok", "db": "ok"}` — uygulama ve DB erişilebilir
- `503 {"status": "error", "db": "unavailable"}` — DB açılamıyor

Docker `HEALTHCHECK`, yük dengeleyici ve izleme araçları bu adresi kullanır.

---

## 3. Windows (waitress + Görev Zamanlayıcı)

### 3.1 Kurulum

```powershell
cd C:\bist30\projem
python -m venv ..\venv
..\venv\Scripts\pip install -r requirements.txt
# projem\.env dosyasını oluşturun (bkz. bölüm 1)
```

TensorFlow istenmiyorsa `requirements.txt` içindeki `tensorflow` satırını atlayarak kurun;
uygulama LSTM yerine ARIMA kullanır.

### 3.2 Sunucuyu çalıştırma

```powershell
$env:HOST = "127.0.0.1"; $env:PORT = "8000"
..\venv\Scripts\python wsgi.py
```

Loglar hem konsola hem `projem\logs\app.log` dosyasına (UTF-8, dönen) yazılır.

### 3.3 Açılışta otomatik başlatma

Görev Zamanlayıcı ile (yönetici PowerShell):

```powershell
schtasks /Create /TN "BIST30 Web" /SC ONSTART /RU SYSTEM /RL HIGHEST `
  /TR "cmd /c cd /d C:\bist30\projem && C:\bist30\venv\Scripts\python.exe wsgi.py"
```

Alternatif olarak [NSSM](https://nssm.cc/) ile Windows hizmeti olarak kurulabilir
(`nssm install BIST30 C:\bist30\venv\Scripts\python.exe wsgi.py`, çalışma dizini `C:\bist30\projem`).

İnternete açılacaksa önüne HTTPS sonlandıran bir reverse proxy (IIS + ARR, Caddy, nginx)
koyun ve `TRUST_PROXY=1`, `SESSION_COOKIE_SECURE=1`, `APP_BASE_URL=https://...` ayarlayın.

### 3.4 Haftalık tahmin işi (isteğe bağlı — GitHub Actions kullanılmıyorsa)

> Tahminler GitHub Actions'ta üretiliyorsa (bkz. 1.1) bu görevi oluşturmayın / devre dışı
> bırakın; uygulama veriyi kendisi çeker.

`run_weekly_forecast.bat` önce veritabanı yedeği alır (`scripts\backup_db.py`), sonra
`weekly_forecast.py`'yi çalıştırır ve sonucu `weekly_forecast_log.txt` dosyasına yazar.
Yedek hatası tahmini durdurmaz ama loga `UYARI` olarak düşer. Her Cuma 19:30:

```powershell
schtasks /Create /TN "BIST30 Haftalik Tahmin" /SC WEEKLY /D FRI /ST 19:30 `
  /TR "C:\bist30\projem\run_weekly_forecast.bat"
```

(`python` venv'deki yorumlayıcı değilse .bat içindeki `python` yerine tam yolu yazın
veya görevi venv etkinleştirilmiş bir ortamda çalıştırın.)

---

## 4. Linux (systemd + cron)

```bash
sudo useradd --system --home /opt/bist30 bist30
cd /opt/bist30   # depo buraya klonlanır
python3.11 -m venv venv
venv/bin/pip install -r projem/requirements.txt
```

`/etc/systemd/system/bist30.service`:

```ini
[Unit]
Description=BIST30 Portfoy (waitress)
After=network.target

[Service]
User=bist30
WorkingDirectory=/opt/bist30/projem
EnvironmentFile=/opt/bist30/projem/.env
Environment=HOST=127.0.0.1 PORT=8000
ExecStart=/opt/bist30/venv/bin/python wsgi.py
Restart=on-failure

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload && sudo systemctl enable --now bist30
curl http://127.0.0.1:8000/healthz
```

Haftalık iş için `run_weekly_forecast.sh` (bat dosyasının eşdeğeri) — yalnızca tahminleri
GitHub Actions yerine bu sunucuda üretmek istiyorsanız (bkz. 1.1; ikisini birden çalıştırmayın). Kullanıcının
crontab'ına (`crontab -e`, sunucu saat dilimi Europe/Istanbul):

```cron
30 19 * * 5 PYTHON=/opt/bist30/venv/bin/python /bin/sh /opt/bist30/projem/run_weekly_forecast.sh >> /opt/bist30/projem/logs/cron.log 2>&1
```

Birden fazla süreç (ör. `gunicorn -w 4 wsgi:app`) çalıştırılacaksa `RATE_LIMIT_BACKEND=sqlite`
ayarlayın; aksi halde her süreç kendi giriş denemesi sayacını tutar.

---

## 5. Docker

Dosyalar depo kökündedir: `Dockerfile`, `.dockerignore`, `docker-compose.yml`.
İmaj `python:3.11-slim` tabanlıdır, root olmayan `app` kullanıcısıyla çalışır ve
`python wsgi.py` (waitress, port 8000) başlatır. Veritabanı, yedekler ve loglar
`/data` biriminde tutulur; imaja hiçbir veritabanı, `.env` veya `.secret_key` kopyalanmaz.

```bash
# TensorFlow'suz (varsayılan; LSTM yerine ARIMA)
docker compose up -d --build
# TensorFlow ile (LSTM; imaj ~1.5 GB büyür)
WITH_TF=1 docker compose build && docker compose up -d

docker compose ps            # STATUS: healthy
docker compose logs -f app
```

- Gizli bilgiler `projem/.env` dosyasından okunur (`env_file`). En azından `SECRET_KEY` ayarlayın.
- Port: `APP_PORT=8080 docker compose up -d` ile ana makine portu değiştirilebilir.
- Mevcut veritabanını birime aktarmak (uygulama durdurulmuşken):

  ```bash
  # Depo kökünde, mpt_veritabani.db dosyasının bulunduğu klasörde:
  docker compose stop app
  docker compose run --rm -v "$PWD:/import:ro" --entrypoint sh backup -c \
    "cp /import/mpt_veritabani.db /data/mpt_veritabani.db && rm -f /data/mpt_veritabani.db-wal /data/mpt_veritabani.db-shm"
  docker compose start app
  ```

  Kopyalama konteyner içinde `app` kullanıcısıyla yapıldığı için dosya sahipliği doğru olur
  (`docker cp` dosyayı root'a ait yazar ve uygulama yazamaz). Kaynak olarak, çalışan bir
  uygulamanın DB'si yerine `python projem/scripts/backup_db.py --dest .` ile alınmış tutarlı
  bir kopya kullanın (WAL içeriği dahil edilir).

### Haftalık iş ve yedek (Docker)

```bash
docker compose run --rm weekly-forecast   # yedek + haftalık tahmin
docker compose run --rm backup            # yalnızca yedek (/data/backups)
```

Ana makinenin crontab'ı ile zamanlama (her Cuma 19:30; GitHub Actions kullanılıyorsa gerekmez,
uygulama konteyneri veriyi kendisi çeker):

```cron
30 19 * * 5 cd /opt/bist30 && docker compose run --rm weekly-forecast >> /var/log/bist30-weekly.log 2>&1
```

Not: LSTM modelleri imaj içindeki `/app/lstm_models` klasöründedir; haftalık işin yeniden
eğittiği modeller iş konteyneri silinince kaybolur (uygulama kayıtlı modelleri kullanmaya
devam eder). Kalıcı olması gerekiyorsa bu klasöre ayrı bir birim bağlayın.

---

## 6. Yedekleme ve geri yükleme

### Yedek alma

```bash
python scripts/backup_db.py                     # MPT_DB_PATH -> BACKUP_DIR, son 14 yedek
python scripts/backup_db.py --keep 30 --dest D:/yedek
```

- Uygulama çalışırken alınabilir (sqlite online backup API; kaynak salt-okunur açılır).
- Kopya `mpt_veritabani_YYYYMMDD_HHMMSS.db` adıyla yazılır, `PRAGMA integrity_check`
  ile doğrulanır; doğrulanamazsa silinir.
- Çıkış kodları: `0` başarılı, `1` beklenmeyen hata, `2` kaynak DB yok, `3` bütünlük kontrolü başarısız.
- Haftalık iş (`run_weekly_forecast.bat` / `.sh`) her çalıştığında önce yedek alır.
- Yedek klasörünü düzenli olarak başka bir diske / buluta kopyalayın (aynı diskteki yedek,
  disk arızasına karşı koruma sağlamaz).

### Geri yükleme

1. Uygulamayı ve zamanlanmış işleri durdurun (`docker compose stop app`, `systemctl stop bist30`
   veya Windows'ta görevi sonlandırın).
2. Mevcut veritabanını kenara alın: `mpt_veritabani.db` → `mpt_veritabani.db.eski`.
3. Eski `mpt_veritabani.db-wal` ve `mpt_veritabani.db-shm` dosyalarını silin
   (geri yüklenen dosyayla uyumsuzdurlar).
4. Seçtiğiniz yedeği `mpt_veritabani.db` adıyla kopyalayın.
5. (İsteğe bağlı) doğrulayın: `python -c "import sqlite3; print(sqlite3.connect('mpt_veritabani.db').execute('PRAGMA integrity_check').fetchone())"` → `('ok',)`
6. Uygulamayı başlatın ve `GET /healthz` ile kontrol edin.

Docker'da:

```bash
docker compose stop app
docker compose run --rm --entrypoint sh backup -c \
  "cp /data/mpt_veritabani.db /data/mpt_veritabani.db.eski && rm -f /data/mpt_veritabani.db-wal /data/mpt_veritabani.db-shm && cp /data/backups/mpt_veritabani_20261218_193000.db /data/mpt_veritabani.db"
docker compose start app
```

---

## 7. Kontrol listesi

- [ ] `SECRET_KEY` ayarlı, `FLASK_DEBUG` kapalı
- [ ] HTTPS arkasında: `TRUST_PROXY=1`, `SESSION_COOKIE_SECURE=1`, `APP_BASE_URL=https://...`
- [ ] SMTP ayarlı (şifre sıfırlama / doğrulama e-postaları), gerekiyorsa `REQUIRE_EMAIL_VERIFICATION=1`
- [ ] `CONTACT_EMAIL`, `DATA_CONTROLLER_NAME` (KVKK sayfaları)
- [ ] Tahminler GitHub Actions'ta üretiliyor (GITHUB_ACTIONS.md); admin panelindeki "Otomatik tahminler"
      kartında son senkronizasyon ve haftalık tarih güncel, yerel haftalık görev **kapalı**
      (ya da Actions yerine yerel iş zamanlandı ve `weekly_forecast_log.txt` kontrol ediliyor)
- [ ] Yedekler başka bir konuma da kopyalanıyor
- [ ] `GET /healthz` izleniyor
