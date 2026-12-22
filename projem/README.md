# 🤖 BIST 30 Portföy Optimizasyonu - ML Destekli Yatırım Sistemi

> Bu dosya `projem/` (uygulama kaynak kodu) için geliştirici odaklı özettir.
> Genel bakış, API listesi ve veritabanı tabloları için depo kökündeki
> [`README.md`](../README.md), üretim kurulumu için [`DEPLOY.md`](DEPLOY.md) dosyasına bakın.

## 📋 Proje Özeti

Bu proje, Modern Portföy Teorisi (MPT) ile yapay zeka/derin öğrenme modellerini birleştirerek BIST 30 hisseleri için optimal portföy önerileri sunan bir web uygulamasıdır (arayüz adı: **PortföyOptim**).

### 🎯 Ana Amaç

Geleneksel portföy optimizasyon yöntemlerini makine öğrenmesi modelleriyle geliştirerek, daha yüksek risk-ayarlı getiri (Sharpe Ratio) ve piyasayı aşan performans (Alpha) elde etmek.

---

## 🏆 Başarı Metrikleri (Backtest Sonuçları)

**Test Dönemi:** Aralık 2024 - Aralık 2025 (1 Yıl)

| Metrik | ML Model | BIST 30 Benchmark | Fark |
|--------|----------|-------------------|------|
| **Toplam Getiri** | %29.36 | %15.43 | **+13.93%** ✅ |
| **Ortalama Aylık Getiri** | %2.32 | %1.30 | +1.02% |
| **Sharpe Ratio** | 0.407 | 0.287 | +0.120 |
| **Kazanma Oranı** | %66.7 | - | - |
| **Max Drawdown** | -7.99% | - | - |
| **Volatilite** | 5.71% | 4.54% | +1.17% |

Canlı (haftalık) tahmin başarısı uygulamadaki **Başarı Karnesi** sekmesinde ve `/portfolio_performance`, `/forecast_summary` sayfalarında güncel olarak izlenir.

---

## 🛠️ Teknolojiler

### Backend
- **Python 3.11**
- **Flask** (+ Flask-Login, Flask-Bcrypt) — web framework, oturum ve şifre özetleme
- **waitress** — üretim WSGI sunucusu (`python wsgi.py`)
- **SQLite** — veritabanı (WAL modu, çevrimiçi yedekleme)

### Makine Öğrenmesi & İstatistik
- **pmdarima / statsmodels** — ARIMA
- **TensorFlow/Keras** — LSTM (opsiyonel; kurulu değilse ARIMA+BL kullanılır)
- **arch** — GARCH volatilite modeli
- **scikit-learn** — ölçekleme / feature engineering

### Veri İşleme ve Görselleştirme
- **pandas**, **numpy**, **scipy**
- **yfinance** — finansal veri
- **Plotly** — interaktif grafikler; **matplotlib/seaborn** — yalnızca `backtest.py` grafikleri

---

## 📦 Kurulum ve Çalıştırma

Tüm komutlar bu klasörden (`projem/`) çalıştırılır.

```bash
pip install -r requirements.txt

# Ortam değişkenleri (opsiyonel; üretimde SECRET_KEY zorunlu)
cp .env.example .env          # Windows: copy .env.example .env

# Tahmin verilerini üret
python batch_job.py           # uzun vade (1/3/6/12 ay) — web arayüzü için gerekli
python weekly_forecast.py     # haftalık tahmin (isteğe bağlı)

# Geliştirme sunucusu -> http://127.0.0.1:5000
python app.py

# Üretim sunucusu (waitress) -> http://127.0.0.1:8000 (HOST/PORT ile değişir)
python wsgi.py
```

Docker (depo kökünden): `docker compose up -d --build` → http://localhost:8000.
Ayrıntılar (Windows hizmeti, systemd, reverse proxy, HTTPS, yedek/geri yükleme): [`DEPLOY.md`](DEPLOY.md).

Ortam değişkenlerinin tamamı açıklamalarıyla [`.env.example`](.env.example) dosyasındadır.

### 🤖 Otomatik tahminler (GitHub Actions)

Haftalık tahmin (her Cuma 19:30 TR) ve aylık beklenen getiriler (ayın son Cuması) **GitHub Actions**'ta
çalışır ve yalnızca piyasa verisini `tahmin-verisi` dalına yayınlar (kurulum: [`GITHUB_ACTIONS.md`](GITHUB_ACTIONS.md)).
Uygulama bu veriyi `market_sync.py` ile **kendiliğinden** çeker: açılıştan ~20 sn sonra ve sonra saatte bir
`durum.json` kontrol edilir; yeni veri varsa indirilir, SHA-256 / tablo listesi doğrulanır, yerel DB yedeklenir,
yalnızca piyasa tabloları birleştirilir ve yeni haftalık tahmin geldiyse **liderlik tablosu yerelde** hesaplanır.

- Tazelik: haftalık sekmede ve `/forecast_summary`'de "Tahminler: <tarih> · GitHub Actions" rozeti (8 günden eskiyse ⚠️),
  admin panelinde durum kartı + **Şimdi senkronize et**, `GET /api/market_data_status`.
- Elle: `python scripts/sync_market_data.py` (`--force`, `--dry-run`, `--status`, `--json`).
- Ayarlar: `MARKET_SYNC_ENABLED`, `MARKET_DATA_BASE_URL`, `MARKET_SYNC_INTERVAL_MINUTES`, `MARKET_SYNC_TIMEOUT` (bkz. `.env.example`).
- Yerel Görev Zamanlayıcı / cron işi (`run_weekly_forecast.bat` / `.sh`) artık **isteğe bağlıdır**; Actions kullanılıyorsa
  çift çalışmayı önlemek için devre dışı bırakın: `schtasks /Change /TN "BIST30 Haftalik Tahmin" /DISABLE`.

---

## 📂 Proje Yapısı

```
projem/
├── app.py                          # Flask uygulaması (geliştirme giriş noktası)
├── wsgi.py                         # Üretim giriş noktası (waitress)
├── config.py                       # Merkezi ayarlar; .env'yi okur
├── security.py                     # CSRF, hız sınırlama, proxy/çerez ayarları
├── auth.py                         # Kullanıcı modeli, kayıtlı portföyler
├── subscriptions.py                # Premium süreleri + denetim kaydı (ödeme yok)
├── logging_config.py               # Konsol + dönen dosya logları
├── batch_job.py                    # Uzun vade ML tahminleri (1/3/6/12 ay)
├── weekly_forecast.py              # Haftalık tahmin oluşturma
├── model_selector.py               # ARIMA/BL/LSTM bileşen performansı, dinamik ağırlıklar
├── lstm_forecast.py                # LSTM modeli (eğitim + tahmin)
├── feature_engineering.py          # 51 teknik gösterge
├── technical_indicators.py         # Teknik analiz göstergeleri
├── macro_features.py, evds_client.py  # Makro rejim, TCMB politika faizi
├── crash_predictor.py              # BIST100 çöküş radarı
├── ipo_predictor.py                # Halka arz tavan süresi tahmini
├── performance_tracker.py          # Bireysel hisse performans takibi
├── portfolio_performance_tracker.py # Portföy seviyesi performans takibi
├── portfolio_vs_ai_scorer.py       # Liderlik tablosu puanlaması
├── forecast_bias_correction.py     # Tahmin bias düzeltmesi
├── backtest.py                     # Backtest ve performans analizi
├── run_weekly_forecast.bat / .sh   # Yedek + haftalık tahmin (yerel, isteğe bağlı; asıl iş GitHub Actions'ta)
├── market_sync.py                  # GitHub Actions tahmin verisini (tahmin-verisi dalı) DB'ye çeker
│
├── routes/                         # HTTP route'ları — her modülde register_routes(app)
│   ├── __init__.py                 # register_all(app): kayıt sırası burada
│   ├── _common.py                  # admin_required, _safe_next_url, ortak sabitler
│   ├── pages.py                    # / ve /api/bist30_live
│   ├── auth_routes.py              # /login, /register, /logout
│   ├── pricing.py                  # /abonelik, /odeme
│   ├── portfolios.py               # kayıtlı portföy API'si, /create_portfolio, /leaderboard
│   ├── optimize.py                 # MPT / ML optimizasyonu, tek hisse tahmini
│   ├── performance.py              # /get_performance, /update_performance, /check_horizon
│   ├── compare.py                  # MPT vs AI/ML karşılaştırma
│   ├── forecast_summary.py         # tahmin özeti + portföy karnesi
│   ├── macro.py                    # çöküş radarı + makro panel
│   ├── ipo.py                      # halka arz uçları
│   ├── account.py                  # şifre sıfırlama, e-posta doğrulama, /hesap
│   ├── admin.py                    # /admin paneli
│   ├── legal.py                    # /kvkk, /kullanim-kosullari, /risk-bildirimi
│   ├── market.py                   # /api/market_data_status + şablon tazelik yardımcısı
│   └── views.py                    # geriye uyumluluk (route kaydetmez)
├── portfolio/optimizer.py          # Monte Carlo optimizasyon
├── forecasting/                    # arima, black_litterman, garch, batch/weekly pipeline, risk_metrics, prices
├── db/                             # schema.py, repository.py, migrate_legacy.py
├── services/                       # charts.py, helpers.py, mailer.py
├── utils/dates.py
├── templates/
│   ├── index.html                  # Ana panel iskeleti (parçaları include eder)
│   ├── index/                      # _styles_*, _sidebar, _topbar, _tab_*, _scripts_* parçaları
│   └── ...                         # landing, login, register, hesap, admin, yasal sayfalar ...
├── data/                           # IPO JSON verileri, backtest raporları
├── scripts/                        # Operasyon/analiz scriptleri (bkz. kök README)
├── testing_db.py                   # Test izolasyonu
└── test_*.py                       # unittest test paketi
```

Veritabanı (`mpt_veritabani.db`), LSTM modelleri (`lstm_models/`) ve yedekler (`backups/`) **depo kökündedir** (bu klasörde değil). Bu klasördeki eski `mpt_veritabani.db` varsa yalnızca tek seferlik taşıma kaynağı olarak salt-okunur açılır.

### Geliştirici notları

- **Route'lar Blueprint kullanmaz:** endpoint adları (`home`, `login`, `leaderboard` ...) şablonlardaki `url_for` çağrılarıyla ve `login_manager.login_view = 'login'` ile uyumlu kalmalıdır. Yeni route eklerken ilgili modülün `register_routes(app)` fonksiyonunu kullanın; yeni modül eklerseniz `routes/__init__.py` içindeki `register_all`'a ekleyin.
- **Ana panel şablonu parçalıdır:** `templates/index.html` yalnızca iskelettir; içerik `templates/index/` altındadır. Her parça kendi satırında ve **girintisiz** include edilir (Jinja her parçanın son satır sonunu siler, include satırının satır sonu bunu telafi eder).
- **Durum değiştiren istekler** (POST/DELETE) CSRF token'ı gerektirir; şablonlarda `{% include '_csrf.html' %}` / `csrf_token()` kullanın.

---

## 🎨 Özellikler

### 1. Ana Panel (`/`)
- Giriş yapmamış kullanıcıya landing sayfası; giriş yapana sekmeli panel
- BIST 30 portföy optimizasyonu, ML destekli vs Klasik MPT karşılaştırması
- Haftalık bülten, yapay zeka tahminleri, halka arz analizi, başarı karnesi, profil
- Etkin sınır grafiği, portföy dağılımı, gelecek simülasyonu (Monte Carlo)

### 2. Karşılaştırma (`/compare`), Performans (`/portfolio_performance`, `/forecast_summary`)
- Klasik MPT ile ML sisteminin getiri/risk/Sharpe karşılaştırması
- Portföy seviyesinde gerçekleşen vs tahmin, alpha, benchmark'ı geçme oranı, VaR
- Hisse bazında yön doğruluğu ve son tahminler

### 3. Hesap ve güvenlik
- Kayıt (KVKK + kullanım koşulları onayı), giriş, POST ile çıkış
- Şifremi unuttum / şifre sıfırlama, e-posta doğrulama, `/hesap` (şifre değiştirme, hesap silme)
- CSRF koruması, giriş/kayıt/sıfırlama hız sınırlama

### 4. Abonelik ve yönetim
- Ücretsiz / Premium / Admin rolleri; süreli Premium ve otomatik süre dolumu
- `/admin` paneli ve `scripts/promote_premium.py` (`--days`, `--until`, `--extend`, `--revoke`), `scripts/promote_admin.py`
- Online ödeme entegrasyonu henüz yok

### 5. Yasal sayfalar
- `/kvkk`, `/kullanim-kosullari`, `/risk-bildirimi` (iletişim ve veri sorumlusu bilgileri ortam değişkenlerinden)

---

## 🔬 Model Metodolojisi

### 1. Getiri Tahmini (3 Model Ensemble)

**ARIMA**
- Otomatik hiperparametre seçimi (pmdarima), teknik + makro exogenous değişkenler

**LSTM**
- Multi-feature modda 3 katmanlı LSTM (128-64-32) + Dropout, Adam optimizer, EarlyStopping
- 51 teknik gösterge ile zenginleştirilmiş girdiler; modeller `lstm_models/` altında önbelleklenir

**Black-Litterman**
- Piyasa ağırlıklarına dayalı denge getirisi ile ARIMA görüşlerini birleştirme

**Dinamik ensemble (`model_selector.py`)**
- Haftalık tahminlerde ARIMA, BL ve LSTM bileşen tahminleri ayrı kolonlarda saklanır
- Gerçekleşen getirilere göre hisse bazlı ARIMA-LSTM ağırlığı hesaplanır (az veride 50/50'ye büzülür, `[0.2, 0.8]` aralığında)

### 2. Risk Tahmini (GARCH)
- GARCH(1,1) ile volatilite tahmini, kovaryans matrisi oluşturma

### 3. Portföy Optimizasyonu
- Monte Carlo simülasyonu (20.000 portföy)
- Maksimum Sharpe / minimum risk / dengeli (risk profiline göre) stratejiler
- Piyasa rejimine (bull/bear/sideways) göre strateji ve getiri ayarı

---

## 🧪 Testler

```bash
python -m unittest discover -p "test_*.py"                     # tüm paket (çevrimdışı)
RUN_NETWORK_TESTS=1 python -m unittest discover -p "test_*.py" # canlı ağ testleri dahil
MPT_TEST_DB_SOURCE=none python -m unittest discover -p "test_*.py"  # boş şemalı DB (CI)
```

- Her test dosyası ilk olarak `import testing_db` yapar: gerçek veritabanı yerine geçici bir kopya/boş şema kullanılır, ağ erişimi kapatılır.
- Yardımcılar: `testing_db.import_app()`, `login_test_user()`, `csrf_headers()`, `fake_yf_download()`.
- Manuel kontrol scriptleri `scripts/check_*.py` olarak adlandırılmıştır; test keşfine girmezler.

---

## 📊 Veri Kaynakları

- **Yahoo Finance (yfinance)**: BIST 30 hisse fiyatları, XU100, USD/TRY, Brent
- **TCMB EVDS**: politika faizi (`EVDS_API_KEY`)
- **BIST 30 Endeksi (XU030.IS)**: benchmark

---

## 🚀 Kullanım Senaryoları

### Senaryo 1: Yıllık Portföy Önerisi
```bash
python batch_job.py   # ML tahminlerini güncelle
python app.py         # web'i başlat, Portföy Robotu sekmesini kullan
```

### Senaryo 2: Haftalık Performans Takibi
```bash
# Her Cuma 19:30 GitHub Actions'ta otomatik çalışır; uygulama sonucu kendisi çeker.
# Hemen çekmek için (veya admin paneli -> "Şimdi senkronize et"):
python scripts/sync_market_data.py
# Yerel alternatif (Actions kullanılmıyorsa): python weekly_forecast.py / run_weekly_forecast.bat
# Ertesi hafta /portfolio_performance sayfası gerçekleşen getirileri otomatik doldurur
```

---

## 📝 Lisans

Bu proje bir bitirme tezi projesidir.

---

## 👤 Yazar

Bilgisayar Mühendisliği Bitirme Projesi

---

## 🙏 Teşekkürler

- Yahoo Finance API
- Python finansal kütüphaneleri topluluğu
- Flask ve Plotly geliştiricileri
