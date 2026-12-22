# PortföyOptim — BIST 30 ML Destekli Portföy Optimizasyonu

Modern Portföy Teorisi (MPT), Black-Litterman dengeleme, ARIMA zaman serisi modelleri ve LSTM derin öğrenmeyi bir araya getirerek BIST 30 hisseleri için getiri/risk tahmini ve optimal portföy önerisi sunan Flask tabanlı web uygulaması.

> **Not:** Uygulama kaynak kodu `projem/` klasöründedir. Veritabanı (`mpt_veritabani.db`), eğitilmiş LSTM modelleri (`lstm_models/`) ve yedekler (`backups/`) depo kökünde tutulur. LSTM modelleri depoya dahildir; veritabanı ve yedekler git'e girmez (`.gitignore`). Konumlar ortam değişkenleriyle değiştirilebilir (`MPT_DB_PATH`, `LSTM_MODELS_DIR`, `BACKUP_DIR`).

---

## İçindekiler

- [Ne Yapar?](#ne-yapar)
- [Mimari](#mimari)
- [ML Pipeline](#ml-pipeline)
- [Otomatik Tahminler (GitHub Actions)](#otomatik-tahminler-github-actions)
- [Web Arayüzü ve API](#web-arayüzü-ve-api)
- [Güvenlik ve Hesap Yönetimi](#güvenlik-ve-hesap-yönetimi)
- [Abonelik ve Yönetici Paneli](#abonelik-ve-yönetici-paneli)
- [Kurulum](#kurulum)
- [Çalıştırma](#çalıştırma)
- [Proje Yapısı](#proje-yapısı)
- [Veritabanı ve Yedekleme](#veritabanı-ve-yedekleme)
- [Konfigürasyon](#konfigürasyon)
- [Testler](#testler)
- [Backtest Sonuçları](#backtest-sonuçları)
- [Sorumluluk Reddi](#sorumluluk-reddi)

---

## Ne Yapar?

PortföyOptim, tek bir platformda şu işlevleri birleştirir:

| Alan | Açıklama |
|------|----------|
| **Uzun vade tahmin** | Her BIST 30 hissesi için 1, 3, 6 ve 12 aylık dönem getirisi (ARIMA + Black-Litterman + LSTM ensemble) |
| **Haftalık tahmin** | 5 iş günlük ufuk; yükseliş olasılığı, dinamik stop-loss, bias düzeltmesi |
| **Bileşen model takibi** | ARIMA, BL ve LSTM tahminleri ayrı ayrı saklanır; gerçekleşen getirilere göre hisse bazlı dinamik ensemble ağırlıkları hesaplanır |
| **Portföy optimizasyonu** | Monte Carlo simülasyonu ile risk profiline göre (düşük/orta/yüksek) optimal ağırlıklar |
| **Performans takibi** | Bireysel hisse ve portföy seviyesinde tahmin doğruluğu; benchmark karşılaştırması |
| **Makro rejim** | USD/TRY, BIST100, Brent petrol ve TCMB politika faizi ile stres skoru |
| **Risk radarı** | BIST100 çöküş olasılığı (RSI, SMA, volatilite sinyalleri) |
| **Halka arz analizi** | Geçmiş IPO verilerine dayalı tavan süresi tahmini ve backtest |
| **Kullanıcı yarışması** | Haftalık liderlik tablosu — kullanıcı portföyü vs AI portföyü |
| **Hesap ve güvenlik** | CSRF koruması, giriş/kayıt hız sınırlama, şifre sıfırlama, e-posta doğrulama, hesap ayarları/silme |
| **Abonelik altyapısı** | Süreli/süresiz Premium, otomatik süre dolumu, denetim kaydı; yönetici paneli (`/admin`) — online ödeme henüz yok |
| **Yasal sayfalar** | KVKK aydınlatma metni, kullanım koşulları, risk bildirimi |
| **İşletim** | waitress ile üretim sunucusu, Docker imajı, `/healthz`, dönen log dosyaları, otomatik veritabanı yedeği |

Arayüzde uygulama adı **PortföyOptim** olarak görünür.

---

## Mimari

```
┌─────────────────────────────────────────────────────────────────────┐
│                         Flask Web Uygulaması                        │
│  app.py (geliştirme) / wsgi.py (waitress, üretim)                   │
│    ├─ security.py      CSRF, hız sınırlama, proxy/çerez ayarları    │
│    ├─ auth.py          Flask-Login kullanıcı modeli                 │
│    ├─ subscriptions.py Premium süreleri + denetim kaydı             │
│    └─ routes/          pages, auth_routes, optimize, portfolios,    │
│                        forecast_summary, ipo, macro, account,       │
│                        admin, legal ...                             │
│  portfolio/optimizer.py · services/charts.py · services/mailer.py   │
└───────────────────────────────┬─────────────────────────────────────┘
                                │ SQLite okuma/yazma
                                ▼
┌─────────────────────────────────────────────────────────────────────┐
│                    mpt_veritabani.db (repo kökü)                    │
│  beklenen_getiriler │ tahminler │ portfoy_performans │ users │ ...  │
└───────────────────────────────▲─────────────────────────────────────┘
                                │
        ┌───────────────────────┴───────────────────────┐
        │                                               │
┌───────┴──────────┐                         ┌──────────┴─────────┐
│   batch_job.py   │                         │ weekly_forecast.py │
│  1/3/6/12 ay     │                         │   5 iş günü        │
└───────┬──────────┘                         └──────────┬─────────┘
        │                                                 │
        ▼                                                 ▼
┌───────────────────────────────────────────────────────────────────┐
│                     forecasting/ paketi                           │
│  arima.py │ black_litterman.py │ garch.py │ batch_pipeline.py     │
│  weekly_pipeline.py │ risk_metrics.py │ prices.py                 │
└───────────────────────────────┬───────────────────────────────────┘
                                │
        ┌───────────────────────┼───────────────────────┬──────────────────┐
        ▼                       ▼                       ▼                  ▼
┌───────────────┐     ┌──────────────────┐     ┌──────────────────┐ ┌────────────────┐
│ lstm_forecast │     │ feature_engineer.│     │ macro_features.py│ │ model_selector │
│ + lstm_models/│     │ 51 teknik gösterge│    │ evds_client.py   │ │ dinamik ağırlık│
└───────────────┘     └──────────────────┘     └──────────────────┘ └────────────────┘
        ▲
        │ yfinance (BIST30, XU100, USDTRY, Brent)
        └─────────────────────────────────────────
```

### Veri kaynakları

- **Yahoo Finance (`yfinance`):** BIST 30 fiyatları, XU100 endeksi, USD/TRY, Brent petrol
- **TCMB EVDS:** Politika faizi serisi (`TP.APIFON4`) — ücretsiz API anahtarı gerekir
- **Yerel JSON:** `projem/data/ipo_history.json`, `upcoming_ipos.json`

---

## ML Pipeline

### Uzun vade — `batch_job.py`

Her BIST 30 hissesi için dört vade ayrı ayrı hesaplanır; sonuçlar `beklenen_getiriler` tablosuna yazılır.

| Vade | İş günü | Kullanım |
|------|---------|----------|
| 1 ay | 22 | Kısa vadeli portföy, ücretsiz kullanıcılar |
| 3 ay | 66 | Orta vade |
| 6 ay | 126 | Orta-uzun vade |
| 12 ay | 252 | Yıllık strateji |

**Akış (her hisse × her vade):**

```
yfinance fiyat verisi (2018 → bugün)
    │
    ├─► Piyasa rejimi tespiti (bull / bear / sideways)
    ├─► Makro rejim overlay (kur şoku, endeks zayıflığı)
    ├─► GARCH(1,1) → yıllık volatilite (tahmini_yillik_risk)
    │
    └─► ARIMA (pmdarima auto-ARIMA + 51 teknik gösterge + makro exog)
            │
            ├─► finalize_arima_period_forecast()
            │     (tarihsel benchmark'a shrink + volatilite bazlı yumuşak clip)
            │
            ├─► Black-Litterman (piyasa cap ağırlıkları + ARIMA view'ları)
            │
            ├─► [USE_LSTM=True] LSTM dönem tahmini
            │     └─► ensemble_period_forecast() — dinamik ARIMA/BL vs LSTM ağırlığı
            │         (yön çelişkisinde LSTM atlanır, aşırı değerler sınırlanır)
            │
            └─► Rejim düzeltmesi → DB'ye kayıt
```

Model etiketi: `ARIMA+BL` veya `ARIMA+BL+LSTM`.

### Haftalık — `weekly_forecast.py`

- **Ufuk:** 5 iş günü (Pazartesi–Cuma)
- **Ek çıktılar:** `prob_up` (yükseliş olasılığı), `stop_loss`, `bias_correction`, portföy VaR95
- **Kayıt:** `tahminler` tablosu; duplicate gün kontrolü yapılır. Yayınlanan ensemble tahminin yanında bileşen tahminleri de saklanır (`arima_tahmini_getiri`, `bl_tahmini_getiri`, `lstm_tahmini_getiri`).
- **Otomasyon:** GitHub Actions (her Cuma 19:30 TR; bkz. [Otomatik Tahminler](#otomatik-tahminler-github-actions)). Yerel alternatif (isteğe bağlı): `projem/run_weekly_forecast.bat` (Windows Görev Zamanlayıcı) veya `projem/run_weekly_forecast.sh` (Linux cron / Docker); ikisi de önce veritabanı yedeği alır. Actions kullanılıyorsa yerel görevi kapatın (çift çalışmayı önlemek için).

## Otomatik Tahminler (GitHub Actions)

Haftalık ve aylık model işleri artık elle çalıştırılmaz; **GitHub Actions** üzerinde zamanlanmıştır:

| İş | Zaman | Ne üretir |
|----|-------|-----------|
| Haftalık tahmin (`weekly_forecast.py`) | Her Cuma 19:30 (TR) | `tahminler`, `portfoy_performans` |
| Aylık beklenen getiriler (`batch_job.py`, 1/3/6/12 ay) | Ayın son Cuması | `beklenen_getiriler` |

Actions yalnızca **piyasa verisini** (kişisel veri yok) depodaki `tahmin-verisi` dalına `tahmin_verisi.db` + `durum.json` olarak yayınlar. Kurulum, elle tetikleme ve sorun giderme: [`projem/GITHUB_ACTIONS.md`](projem/GITHUB_ACTIONS.md).

Uygulama (kullanıcıların bulunduğu gerçek DB ile kendi bilgisayarınızda/sunucunuzda çalışan) bu veriyi **kendiliğinden çeker** (`projem/market_sync.py`):

1. Açılıştan ~20 sn sonra ve sonra saatte bir `durum.json` kontrol edilir (ETag; değişiklik yoksa indirme yok).
2. Yeni veri varsa DB indirilir, SHA-256 ve tablo listesi doğrulanır (kullanıcı tablosu içeren dosya reddedilir), yerel DB yedeklenir, yalnızca piyasa tabloları birleştirilir.
3. Yeni bir haftalık tahmin geldiyse **liderlik tablosu yerelde hesaplanır** (kullanıcı portföyleri GitHub'a hiç gitmez).
4. Arayüz: haftalık sekmede ve `/forecast_summary`'de **"Tahminler: <tarih> · GitHub Actions"** rozeti (8 günden eskiyse uyarı); admin panelinde durum kartı ve **Şimdi senkronize et** düğmesi; `GET /api/market_data_status` (JSON).
5. Elle: `cd projem && python scripts/sync_market_data.py [--force] [--dry-run] [--status]`.

Ayarlar: `MARKET_SYNC_ENABLED`, `MARKET_DATA_BASE_URL`, `MARKET_SYNC_INTERVAL_MINUTES`, `MARKET_SYNC_TIMEOUT` … (bkz. `projem/.env.example`). **Yerel Windows Görev Zamanlayıcı / cron haftalık görevi artık isteğe bağlıdır ve Actions kullanılıyorsa devre dışı bırakılmalıdır** (`schtasks /Change /TN "BIST30 Haftalik Tahmin" /DISABLE`); aksi halde tahmin iki kez üretilir.

### Bileşen model takibi ve ağırlıklar — `model_selector.py`

- Gerçekleşen getirisi dolmuş haftalık satırlarda ARIMA tarafı (BL ile dengelenmiş ARIMA görüşü; yoksa ham ARIMA) ile LSTM aynı haftalar üzerinden (eşleştirilmiş örnek) karşılaştırılır.
- Yeterli örnek yoksa 50/50; varsa ters hata / yön doğruluğuna dayalı ham ağırlık, örnek sayısı küçükken 50/50'ye doğru büzülür ve `[0.2, 0.8]` aralığına kırpılır.
- Ağırlıklar hem haftalık pipeline'da (`forecasting/weekly_pipeline.py`) hem `batch_job.py`'de kullanılır; `scripts/model_performance_report.py` hisse bazlı raporu üretir.

### Feature engineering

`feature_engineering.py` 51 teknik gösterge üretir: RSI, MACD, Bollinger bantları, hacim osilatörleri, trend göstergeleri vb. Bu özellikler hem ARIMA exogenous değişkenleri hem de LSTM girdileri olarak kullanılır.

### LSTM modelleri

- TensorFlow/Keras tabanlı 3 katmanlı multi-feature LSTM (Keras 3 `.keras` formatı)
- Modeller `lstm_models/{TICKER}_model.keras` olarak önbelleğe alınır (30 hisse × 3 dosya: model, scaler, meta)
- Multi-feature modda güvenilir pencere 5 gün; uzun ufuklarda geometrik extrapolasyon uygulanır
- TensorFlow kurulu değilse pipeline ARIMA+BL ile devam eder (Docker imajı varsayılan olarak TensorFlow'suz derlenir; `WITH_TF=1` ile dahil edilir)

### Makro katmanı

`macro_features.py` şu sinyalleri üretir:

- `usdtry_mom_5d`, `usdtry_vol_10d` — kur momentumu ve volatilitesi
- `xu100_mom_5d`, `xu100_trend` — endeks momentumu
- `brent_mom_10d` — petrol fiyatı
- TCMB politika faizi (`evds_client.py` üzerinden)

Makro stres skoru (0–1) rejim tespitini güçlendirir. Veri indirilemezse pipeline makrosuz çalışmaya devam eder.

---

## Web Arayüzü ve API

### Sayfalar

| Route | Açıklama |
|-------|----------|
| `/` | Giriş yoksa landing, varsa ana panel (sekmeler: genel bakış, haftalık bülten, portföy robotu, halka arz, yapay zeka tahminleri, başarı karnesi, profil) |
| `/login`, `/register`, `/logout` | Giriş, kayıt (KVKK/kullanım koşulları onayı zorunlu), çıkış (yalnızca POST) |
| `/sifremi-unuttum`, `/sifre-sifirla/<token>` | Şifre sıfırlama (imzalı, süreli bağlantı) |
| `/verify-email/<token>`, `/verify-email/resend` | E-posta doğrulama |
| `/hesap` | Hesabım: üyelik bilgisi, şifre değiştirme (`/hesap/sifre`), hesap silme (`/hesap/sil`) |
| `/compare` | Klasik MPT vs AI/ML karşılaştırması |
| `/forecast_summary` | Bireysel hisse tahmin performansı |
| `/portfolio_performance` | Portföy seviyesi performans (alpha, VaR) |
| `/leaderboard` | Haftalık kullanıcı vs AI sıralaması |
| `/create_portfolio` | 5 hisselik yarışma portföyü oluşturma |
| `/abonelik` | Fiyatlandırma ve Premium özellikler (`/odeme` şimdilik bilgi sayfası) |
| `/admin` | Yönetici paneli (yalnızca admin) |
| `/kvkk`, `/kullanim-kosullari`, `/risk-bildirimi` | Yasal sayfalar |
| `/healthz` | Sağlık kontrolü (giriş gerektirmez; DB erişimini doğrular) |

### Temel API uçları

| Endpoint | Method | Açıklama |
|----------|--------|----------|
| `/api/bist30_live` | GET | Canlı BIST30 fiyat özeti |
| `/optimize` | POST | Seçili hisseler için klasik MPT |
| `/optimize_bist30_ml` | GET | ML destekli BIST30 Monte Carlo optimizasyonu |
| `/optimize_bist30_ml_with_horizon` | GET | Vade (`months`), `top_n`, `risk_profile` parametreleri |
| `/get_single_stock_forecast` | GET | Tek hisse ML tahmini (`ticker`, `months`) |
| `/api/compare_methods` | POST | MPT vs AI/ML JSON karşılaştırması |
| `/api/forecast_summary` | GET | Tahmin doğruluk özeti (otomatik backfill) |
| `/api/portfolio_performance` | GET | Portföy performans metrikleri (giriş gerekir) |
| `/get_performance`, `/check_horizon` | GET | Model performans metrikleri, tahmin ufku durumu |
| `/update_performance` | POST | Gerçekleşen getirileri doldurma (yalnızca admin) |
| `/api/crash_radar` | GET | BIST100 çöküş olasılığı |
| `/api/macro_dashboard` | GET | Makro stres skoru ve kur/endeks metrikleri |
| `/api/upcoming_ipos`, `/api/active_ipos` | GET | Yaklaşan halka arzlar |
| `/api/ipo_history`, `/api/ipo_validate` | GET | Geçmiş halka arz verisi ve bütünlük kontrolü |
| `/api/predict_ipo` | POST | Halka arz tavan süresi tahmini |
| `/api/ipo_backtest`, `/api/ipo_user_tasks` | GET | IPO modeli leave-one-out backtest, manuel görevler |
| `/api/portfolios`, `/api/portfolios/<id>` | GET/POST/DELETE | Kayıtlı portföyler |
| `/api/market_data_status` | GET | GitHub Actions tahmin verisinin tazeliği (son senkronizasyon, haftalık tarih, `stale`) |
| `/admin/market-sync` | POST | Tahmin verisini şimdi senkronize et (yalnızca admin) |

Durum değiştiren tüm istekler (POST/DELETE) CSRF token'ı gerektirir (`csrf_token` form alanı veya `X-CSRFToken` başlığı; ana sayfadaki `fetch` çağrıları bunu otomatik ekler).

### Freemium modeli

| Özellik | Ücretsiz | Premium / Admin |
|---------|----------|-----------------|
| ML portföy optimizasyonu | 1 kez demo | Sınırsız |
| Vade seçimi | Sadece 1 ay | 1 / 3 / 6 / 12 ay |
| Tek hisse tahmini | İstediği 2 hisse | Tüm BIST 30 |
| Portföy performans arşivi | Sınırlı | Tam erişim |

---

## Güvenlik ve Hesap Yönetimi

- **CSRF:** Oturum tabanlı token (`security.py`); tüm şablonlar `_csrf.html` ile token'ı ekler.
- **Hız sınırlama:** Giriş (IP+e-posta ve IP bazında), kayıt, şifre sıfırlama, doğrulama e-postası ve şifre değiştirme için kayan pencere sınırları. Varsayılan bellek içi; çok süreçli dağıtımda `RATE_LIMIT_BACKEND=sqlite`.
- **Şifre sıfırlama / e-posta doğrulama:** İmzalı, süreli token'lar; e-postalar `services/mailer.py` ile SMTP üzerinden gönderilir (SMTP yoksa loga yazılır). `REQUIRE_EMAIL_VERIFICATION=1` ile doğrulanmamış hesapların girişi engellenir; varsayılan yumuşak modda ana sayfada uyarı bandı gösterilir.
- **Oturum:** `SECRET_KEY` ortam değişkeni (yoksa `.secret_key` dosyasında üretilir), şifre değişince geçersizleşen oturumlar, open-redirect korumalı `next` parametresi, reverse proxy desteği (`TRUST_PROXY`) ve HTTPS çerezleri (`SESSION_COOKIE_SECURE`).

## Abonelik ve Yönetici Paneli

- `subscriptions.py`: süreli (`premium_until`) veya süresiz Premium, süresi dolanların otomatik düşürülmesi ve `subscription_events` denetim kaydı. **Online ödeme entegrasyonu yoktur**; Premium elle verilir.
- `/admin` (yalnızca admin): kullanıcı listesi, Premium verme/uzatma/kaldırma, admin yetkisi.
- Komut satırından:

```bash
cd projem
python scripts/promote_premium.py kullanici@ornek.com              # süresiz Premium
python scripts/promote_premium.py kullanici@ornek.com --days 30    # 30 günlük Premium
python scripts/promote_premium.py kullanici@ornek.com --extend 30  # mevcut süreye ekle
python scripts/promote_premium.py kullanici@ornek.com --revoke     # Premium'u kaldır
python scripts/promote_admin.py   kullanici@ornek.com              # admin yap
```

---

## Kurulum

### Gereksinimler

- Python 3.11 (bağımlılık sürümleri bu sürüme göre sabitlenmiştir; CI da 3.11 kullanır)
- Windows / Linux / macOS (veya Docker)
- İnternet bağlantısı (yfinance, opsiyonel EVDS)

### Adımlar

```bash
# 1. Depoyu klonlayın
git clone <repo-url>
cd projem24032026/projem

# 2. Bağımlılıkları kurun (TensorFlow opsiyoneldir; kurulmazsa LSTM atlanır)
pip install -r requirements.txt

# 3. Ortam değişkenleri (opsiyonel; üretimde SECRET_KEY zorunlu)
cp .env.example .env        # Windows: copy .env.example .env
# .env içinde gereken satırların başındaki # işaretini kaldırıp doldurun

# 4. Uzun vade ML tahminlerini üretin (web arayüzü için gerekli)
python batch_job.py

# 5. Haftalık tahminleri üretin (performans sayfaları için önerilir)
python weekly_forecast.py

# 6. Web sunucusunu başlatın (geliştirme)
python app.py
```

Uygulama: **http://127.0.0.1:5000**

> `batch_job.py` tüm vadeler ve LSTM ile çalıştırıldığında 30–60+ dakika sürebilir.

---

## Çalıştırma

### Sunucu

| Ortam | Komut | Adres |
|-------|-------|-------|
| Geliştirme | `cd projem && python app.py` | http://127.0.0.1:5000 |
| Üretim (waitress) | `cd projem && python wsgi.py` | `HOST`/`PORT` (varsayılan http://127.0.0.1:8000) |
| Docker | `docker compose up -d --build` (depo kökünde) | http://localhost:8000 |

Üretim kurulumu (Windows hizmeti, Linux systemd, Docker, reverse proxy, yedek/geri yükleme): [`projem/DEPLOY.md`](projem/DEPLOY.md)

### Periyodik işler

| İş | Komut | Önerilen sıklık |
|----|-------|-----------------|
| Haftalık tahmin + aylık batch | **GitHub Actions** (otomatik; uygulama sonucu kendisi çeker) | Her Cuma 19:30 / ayın son Cuması |
| Tahmin verisini elle çekme | `cd projem && python scripts/sync_market_data.py` (`--force`, `--dry-run`) | Gerektiğinde (uygulama saatte bir zaten kontrol eder) |
| Uzun vade ML batch (yerel, isteğe bağlı) | `cd projem && python batch_job.py` | Actions kullanılmıyorsa aylık |
| Haftalık tahmin (yerel, isteğe bağlı) | `projem/run_weekly_forecast.bat` / `projem/run_weekly_forecast.sh` | Actions kullanılmıyorsa her Cuma 19:30 — Actions ile birlikte çalıştırmayın |
| Haftalık tahmin (Docker, isteğe bağlı) | `docker compose run --rm weekly-forecast` | Actions kullanılmıyorsa her Cuma (cron) |
| Veritabanı yedeği | `cd projem && python scripts/backup_db.py` | Günlük / tahmin öncesi |

### Yardımcı scriptler (`projem/scripts/`)

`projem/` klasöründen `python scripts/<ad>.py` şeklinde çalıştırılır. Manuel kontrol scriptleri `check_*.py` olarak adlandırılmıştır (eski adları `test_*.py` idi); böylece test keşfi yalnızca gerçek testleri bulur.

| Script | Amaç |
|--------|------|
| `sync_market_data.py` | GitHub Actions tahmin verisini yerel DB'ye çek (`--force`, `--dry-run`, `--status`, `--json`) |
| `backup_db.py` | Çevrimiçi SQLite yedeği + bütünlük kontrolü + saklama (`--keep`, `--dest`, `--db`) |
| `promote_premium.py` | Premium ver/uzat/kaldır (`--days`, `--until`, `--extend`, `--revoke`) |
| `promote_admin.py` | Admin yetkisi ver/al (`--premium-days`, `--revoke`) |
| `cleanup_stale_tickers.py` | BIST30 listesinden çıkmış hisselerin eski kayıtları (varsayılan dry-run; `--apply` önce yedek alır) |
| `check_evds_connection.py` | EVDS API bağlantı kontrolü |
| `check_forecasts.py`, `check_portfolio.py` | Veritabanındaki tahmin / portföy kayıtlarını inceleme |
| `check_all_mpt.py`, `check_custom_mpt.py` | MPT optimizasyonu manuel kontrolleri |
| `check_macro_live.py` | Makro açık/kapalı kısa karşılaştırma (canlı veri) |
| `model_performance_report.py` | Hisse bazlı model (ARIMA/LSTM/ensemble) performans raporu |
| `calibrate_probability.py` | Yükseliş olasılığı kalibrasyonu (Brier skoru) |
| `run_bias_backtest.py` | Ham vs bias-düzeltilmiş tahmin backtest'i |
| `run_macro_backtest_report.py`, `compare_macro_forecasts.py` | Makro feature backtest / karşılaştırma |
| `run_ipo_backtest.py`, `verify_ipo_ceiling_days.py`, `ipo_manual_verification.py` | IPO modeli backtest ve veri doğrulama |
| `recalc_benchmarks.py`, `verify_portfolio_performance.py` | Portföy karnesi benchmark/alpha yeniden hesaplama ve doğrulama |
| `clean_forecasts.py`, `remove_duplicate.py` | Karneden hatalı/yinelenen kayıtları silme (tek seferlik bakım) |

Operasyon rehberi: [`projem/haftalik_tahmin_rehberi.md`](projem/haftalik_tahmin_rehberi.md)

---

## Proje Yapısı

```
projem24032026/
├── README.md                    # Bu dosya
├── Dockerfile, docker-compose.yml, .dockerignore
├── .github/workflows/tests.yml  # CI: unittest + Docker duman testi
├── mpt_veritabani.db            # Ana SQLite veritabanı (git'e girmez)
├── backups/                     # Veritabanı yedekleri (git'e girmez)
├── lstm_models/                 # Önceden eğitilmiş LSTM modelleri (30 hisse, depoda)
│   └── {TICKER}_model.keras | _scaler.pkl | _meta.pkl
│
└── projem/                      # Uygulama kaynak kodu
    ├── app.py                   # Flask uygulaması (geliştirme: python app.py)
    ├── wsgi.py                  # Üretim giriş noktası (waitress)
    ├── config.py                # Merkezi ayarlar (.env okunur)
    ├── .env.example             # Tüm ortam değişkenleri (örnek)
    ├── security.py              # CSRF, hız sınırlama, proxy/çerez ayarları
    ├── auth.py                  # Kullanıcı modeli ve portföy kayıtları
    ├── subscriptions.py         # Premium süreleri, denetim kaydı
    ├── logging_config.py        # Konsol + dönen dosya logları
    ├── batch_job.py             # Uzun vade ML batch (1/3/6/12 ay)
    ├── weekly_forecast.py       # Haftalık 5 günlük tahmin
    ├── lstm_forecast.py         # LSTM eğitim ve tahmin
    ├── feature_engineering.py   # 51 teknik gösterge
    ├── macro_features.py        # Makro rejim ve stres skoru
    ├── evds_client.py           # TCMB EVDS API istemcisi
    ├── model_selector.py        # Bileşen performansı, dinamik ensemble ağırlıkları
    ├── ipo_predictor.py         # Halka arz tavan süresi tahmini
    ├── crash_predictor.py       # BIST100 çöküş radarı
    ├── performance_tracker.py   # Bireysel hisse tahmin backfill
    ├── portfolio_performance_tracker.py
    ├── portfolio_vs_ai_scorer.py
    ├── backtest.py              # Geçmiş performans analizi
    ├── run_weekly_forecast.bat / .sh  # Yedek + haftalık tahmin otomasyonu
    ├── DEPLOY.md                # Dağıtım rehberi
    │
    ├── routes/                  # HTTP route'ları (Blueprint yok; endpoint adları sabit)
    │   ├── __init__.py          # register_all(app): tüm modülleri sırayla kaydeder
    │   ├── _common.py           # admin_required, güvenli next, ortak sabitler
    │   ├── pages.py             # /, /api/bist30_live
    │   ├── auth_routes.py       # /login, /register, /logout
    │   ├── pricing.py           # /abonelik, /odeme
    │   ├── portfolios.py        # /api/portfolios, /create_portfolio, /leaderboard
    │   ├── optimize.py          # /optimize*, /get_single_stock_forecast
    │   ├── performance.py       # /get_performance, /update_performance, /check_horizon
    │   ├── compare.py           # /compare, /api/compare_methods
    │   ├── forecast_summary.py  # tahmin özeti + portföy karnesi (sayfa + API)
    │   ├── macro.py             # /api/crash_radar, /api/macro_dashboard
    │   ├── ipo.py               # /api/*ipo*
    │   ├── account.py           # şifre sıfırlama, e-posta doğrulama, /hesap
    │   ├── admin.py             # /admin paneli
    │   ├── legal.py             # /kvkk, /kullanim-kosullari, /risk-bildirimi
    │   └── views.py             # geriye uyumluluk (yalnızca yeniden dışa aktarım)
    ├── portfolio/optimizer.py   # Monte Carlo optimizasyon
    ├── forecasting/             # arima, black_litterman, garch, batch/weekly pipeline, risk_metrics, prices
    ├── db/                      # schema.py, repository.py, migrate_legacy.py
    ├── services/                # charts.py (Plotly), helpers.py, mailer.py (SMTP)
    ├── utils/dates.py
    ├── templates/               # Jinja şablonları
    │   ├── index.html           # Ana panel iskeleti
    │   └── index/               # Ana panelin parçaları (stiller, sekmeler, script'ler)
    ├── data/                    # IPO JSON verileri, backtest raporları
    ├── scripts/                 # Operasyon ve analiz scriptleri
    ├── testing_db.py            # Test izolasyonu (geçici DB, ağ kapalı)
    └── test_*.py                # unittest test paketi
```

### BIST 30 hisse listesi

30 hisse (`config.py`): AEFES, AKBNK, ASELS, ASTOR, BIMAS, DSTKF, EKGYO, ENKAI, EREGL, FROTO, GARAN, GUBRF, ISCTR, KCHOL, TRALT, KRDMD, MGROS, PETKM, PGSUS, SAHOL, SASA, SISE, TAVHL, TCELL, THYAO, TOASO, TTKOM, TUPRS, ULKER, YKBNK (`.IS` suffix ile).

---

## Veritabanı ve Yedekleme

Ana veritabanı: `mpt_veritabani.db` (repo kökü; `MPT_DB_PATH` ile değiştirilebilir). Eski sürümlerdeki `projem/mpt_veritabani.db` yalnızca tek seferlik taşıma kaynağıdır (salt-okunur açılır).

| Tablo | Amaç |
|-------|------|
| `beklenen_getiriler` | Uzun vade ML tahminleri — PK: `(ticker, horizon_ay)` |
| `tahminler` | Haftalık bireysel tahminler (ensemble + ARIMA/BL/LSTM bileşenleri) + gerçekleşen getiri |
| `portfoy_performans` | Haftalık portföy tahmini, benchmark, alpha, VaR95 |
| `users` | Auth, premium/admin/demo bayrakları, `premium_until`, `email_verified`, `terms_accepted_at`, `free_stock_views` |
| `subscription_events` | Premium/admin değişikliklerinin denetim kaydı |
| `user_portfolios` | Kayıtlı portföy ağırlıkları (JSON) |
| `leaderboard` | Haftalık kullanıcı vs AI getirisi |
| `rate_limit_hits` | Hız sınırlama sayaçları (yalnızca `RATE_LIMIT_BACKEND=sqlite`) |
| `app_meta` | Şema/migrasyon durum bilgisi |

**Yedekleme:** `python scripts/backup_db.py` uygulama çalışırken tutarlı bir kopya alır, `PRAGMA integrity_check` ile doğrular ve en yeni `BACKUP_KEEP` (varsayılan 14) yedeği `BACKUP_DIR` (varsayılan `backups/`) altında tutar. Haftalık tahmin scriptleri tahminden önce otomatik yedek alır. Geri yükleme adımları: [`projem/DEPLOY.md`](projem/DEPLOY.md#6-yedekleme-ve-geri-yükleme).

---

## Konfigürasyon

- Kod içi model ayarları: `projem/config.py`
- Ortam değişkenleri: `projem/.env` (örnek ve açıklamalar: [`projem/.env.example`](projem/.env.example); tam tablo: [`projem/DEPLOY.md`](projem/DEPLOY.md#1-ortam-değişkenleri))

| Ayar | Varsayılan | Açıklama |
|------|------------|----------|
| `USE_LSTM` | `True` | LSTM ensemble aktif |
| `USE_MACRO_FEATURES` | `True` | Makro exog + rejim overlay |
| `USE_EVDS_INTEREST` | `True` | TCMB politika faizi |
| `ANNUAL_ARIMA_CLIP_MAX` | `0.80` | Yıllık tahmin üst/alt sınırı (±%80) |
| `ENSEMBLE_ARIMA_W` / `ENSEMBLE_LSTM_W` | `0.5` / `0.5` | Varsayılan ensemble ağırlıkları (model_selector veri oldukça dinamik ayarlar) |
| `RISK_FREE_RATE` | `0.40` | Yıllık risksiz faiz (Türkiye bağlamı) |
| `SECRET_KEY` | `.env` / `.secret_key` | Flask oturum anahtarı |
| `EVDS_API_KEY` | `.env` | TCMB EVDS API anahtarı |
| `SMTP_*`, `APP_BASE_URL` | `.env` | Şifre sıfırlama / doğrulama e-postaları |
| `FLASK_DEBUG` | `false` | Debug modu (üretimde kapalı) |

---

## Testler

Tüm testler `unittest` tabanlıdır; `projem/` klasöründen çalıştırın:

```bash
cd projem

# Tüm test paketi (CI ile aynı komut)
python -m unittest discover -p "test_*.py"

# Tek modül
python -m unittest test_integration -v

# Ağ gerektiren canlı testler dahil (yfinance vb.)
RUN_NETWORK_TESTS=1 python -m unittest discover -p "test_*.py"
# Windows PowerShell: $env:RUN_NETWORK_TESTS="1"; python -m unittest discover -p "test_*.py"

# Gerçek DB kopyası yerine boş şemalı DB ile (CI'daki durum)
MPT_TEST_DB_SOURCE=none python -m unittest discover -p "test_*.py"
```

**İzolasyon (`testing_db.py`):** Her test dosyası proje modüllerinden önce `import testing_db` yapar.

- Gerçek veritabanına asla dokunulmaz: geçici bir klasöre (varsa) gerçek DB'nin dosya kopyası ya da boş şemalı yeni bir DB kurulur, `MPT_DB_PATH` buna yönlendirilir; gerçek/legacy DB'ye bağlantı denemesi hata verir.
- Ağ varsayılan olarak kapalıdır (`yfinance`, `requests`, `urllib` engellenir); ağ isteyen testler mock'lanır veya `RUN_NETWORK_TESTS=1` yoksa atlanır.
- Yardımcılar: `import_app()`, `login_test_user()`, `csrf_headers()`, `fake_yf_download()`.
- TensorFlow kurulu değilse (ör. CI) LSTM testleri atlanır; kayıtlı model bulunamazsa model duman testi atlanır. Canlı veri gerekmez.

---

## Backtest Sonuçları

**Test dönemi:** Aralık 2024 – Aralık 2025 (1 yıl)

| Metrik | ML Model | BIST 30 Benchmark | Fark |
|--------|----------|-------------------|------|
| Toplam Getiri | %29.36 | %15.43 | **+%13.93** |
| Ortalama Aylık Getiri | %2.32 | %1.30 | +1.02% |
| Sharpe Ratio | 0.407 | 0.287 | +0.120 |
| Kazanma Oranı | %66.7 | — | — |
| Max Drawdown | -7.99% | — | — |

Detaylı backtest: `projem/backtest.py` ve `projem/scripts/model_performance_report.py`

---

## Sorumluluk Reddi

Bu proje bir **bitirme tezi** çalışmasıdır. Sunulan tahminler, portföy önerileri ve analizler yatırım tavsiyesi niteliği taşımaz. Geçmiş performans gelecekteki sonuçların garantisi değildir. Yatırım kararlarınızı kendi araştırmanız ve risk toleransınız doğrultusunda alınız. Ayrıntılar uygulamadaki `/risk-bildirimi` sayfasındadır.

---

## Ek Dokümantasyon

- [`projem/README.md`](projem/README.md) — Modül bazlı açıklamalar ve geliştirici notları
- [`projem/DEPLOY.md`](projem/DEPLOY.md) — Dağıtım, ortam değişkenleri, yedek/geri yükleme
- [`projem/GITHUB_ACTIONS.md`](projem/GITHUB_ACTIONS.md) — Model işlerinin GitHub Actions'ta zamanlanması ve `tahmin-verisi` dalı
- [`projem/haftalik_tahmin_rehberi.md`](projem/haftalik_tahmin_rehberi.md) — Haftalık tahmin operasyon rehberi

## Lisans

Bitirme tezi projesi — akademik kullanım.
