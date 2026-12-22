# Model İşleri GitHub Actions'ta

Haftalık tahmin (her Cuma) ve aylık beklenen getiriler (ayın son Cuması) artık
bilgisayarınızın açık olmasını gerektirmeden **GitHub Actions** üzerinde çalışır.

- İş akışı: `.github/workflows/model-jobs.yml`
- Çalıştırıcı script: `projem/scripts/run_market_jobs.py`
- Paketleme / doğrulama / birleştirme: `projem/market_data.py`
- Seed üretimi: `projem/scripts/export_market_data.py`

## Nasıl çalışır?

Kullanıcı verisi içeren veritabanı (`mpt_veritabani.db`) **sizin bilgisayarınızda kalır**,
GitHub'a hiçbir zaman gönderilmez. GitHub yalnızca **piyasa verisini** üretir:

| Tablo | İçerik |
|---|---|
| `tahminler` | Hisse bazlı haftalık tahminler (+ ARIMA/BL/LSTM bileşenleri, gerçekleşen getiriler) |
| `portfoy_performans` | Haftalık portföy tahmini ve karnesi |
| `beklenen_getiriler` | 1/3/6/12 ay vadeli beklenen getiriler (aylık iş) |

Bu üç tablo, `tahmin-verisi` adlı ayrı (yetim / orphan) bir dalda iki dosya olarak
yayınlanır:

- `tahmin_verisi.db` — yalnızca bu üç tablo + `market_meta` (users, user_portfolios,
  leaderboard, abonelikler vb. **yoktur**; her yayında `market_data.validate_market_db`
  ile kontrol edilir, yasak/bilinmeyen tablo varsa yayın yapılmaz).
- `durum.json` — son güncelleme zamanı, iş türü, haftalık tahmin tarihi, satır sayıları,
  `db_sha256` ve Actions çalışma linki.

Uygulama bu dosyayı indirip kendi veritabanına **birleştirir** (`market_data.merge_market_db`):
yeni satırlar eklenir, mevcut satırlar güncellenir; yerelde dolu olan bir değer
(ör. gerçekleşen getiri) GitHub'dan gelen boş (NULL) değerle ezilmez. Liderlik tablosu
kullanıcı verisi gerektirdiği için GitHub'da hesaplanmaz (`MPT_SKIP_LEADERBOARD=1`),
senkronizasyondan sonra uygulama tarafında hesaplanır.

## Ne zaman çalışır?

| Zaman | İş |
|---|---|
| Her **Cuma 19:30** (İstanbul) — cron `30 16 * * 5` (UTC) | Haftalık tahmin (`weekly_forecast.run_weekly_forecast_job`, LSTM açık) |
| **Ayın son Cuması** 19:30 | Haftalık + aylık beklenen getiriler (`batch_job.run_bist30_ml_batch`) |

Notlar:
- Türkiye yıl boyu UTC+3 olduğundan cron saati sabittir. Borsa 18:00'de kapanır.
- GitHub zamanlanmış işleri yoğunlukta birkaç dakika (bazen daha fazla) geciktirebilir.
- "Ayın son Cuması" İstanbul tarihine göre hesaplanır (`market_data.is_last_friday_of_month`).
- Zamanlanmış iş akışları **yalnızca varsayılan dalda (master)** çalışır: dosya master'a
  birleştirilmeden zamanlama devreye girmez.
- Herkese açık depolarda 60 gün boyunca hiç commit olmazsa GitHub zamanlanmış iş
  akışlarını kapatabilir; Actions sekmesinden yeniden etkinleştirin.

## İlk kurulum: seed verisini yüklemek (bir kez)

İş akışı mevcut tahmin geçmişinin üzerine ekleme yapar; bu yüzden önce yerel
veritabanınızdaki piyasa verisini `tahmin-verisi` dalına yüklemeniz gerekir. Dal yoksa
iş akışı _"önce seed verisini yükleyin"_ hatasıyla durur.

1. Seed'i üretin (gerçek DB **salt-okunur** açılır, hiçbir şey yazılmaz):

   ```bash
   cd projem
   python scripts/export_market_data.py --src ../mpt_veritabani.db --out ../../tahmin-seed --job seed
   python market_data.py validate ../../tahmin-seed/tahmin_verisi.db --status ../../tahmin-seed/durum.json
   ```

2. Seed klasöründen yetim dalı oluşturup gönderin (proje deposuna dokunmaz):

   ```bash
   cd ../../tahmin-seed
   git init -b tahmin-verisi
   git add -f tahmin_verisi.db durum.json
   git commit -m "tahmin verisi: seed"
   git remote add origin https://github.com/EnesKaraca44/bist30-portfoy-optimizasyonu.git
   git push origin tahmin-verisi
   ```

   (`*.db` dosyaları `.gitignore`'da olduğu için `git add -f` gerekir.)

3. GitHub'da **Actions → model-jobs → Run workflow** ile bir kez elle çalıştırıp
   sonucu doğrulayın (aşağıya bakın).

## Gizli anahtarlar (Secrets)

| Secret | Gerekli mi? | Açıklama |
|---|---|---|
| `EVDS_API_KEY` | İsteğe bağlı | TCMB EVDS politika faizi. Yoksa makro özellikler yfinance verisiyle devam eder. |

Eklemek için: depo **Settings → Secrets and variables → Actions → New repository secret**.
`SECRET_KEY` her çalışmada rastgele üretilir (uygulama çalıştırılmadığı için kalıcı
olması gerekmez). Başka bir anahtar gerekmez; dala yazmak için yerleşik `GITHUB_TOKEN`
(`permissions: contents: write`) kullanılır.

## Elle çalıştırma

**Actions → model-jobs → Run workflow** ve `job` seçimi:

| Seçenek | Ne yapar? |
|---|---|
| `auto` (varsayılan) | Haftalık; bugün ayın son Cuması ise aylık da |
| `weekly` | Yalnızca haftalık tahmin |
| `monthly` | Yalnızca aylık beklenen getiriler |
| `both` | İkisi birden |

Kod her zaman varsayılan daldan (master) alınır.

## Doğrulama

1. Çalışma sayfasındaki **Summary**: iş sonuçları, `weekly_forecast_date`, satır sayıları,
   "yeni veri / değişiklik yok".
2. `tahmin-verisi` dalında yeni commit: `tahmin verisi: weekly 2026-12-25 [skip ci]`.
3. `durum.json` içeriği (GitHub'da dalı açıp görüntüleyin).
4. Yerelde indirilen dosyayı doğrulamak için:

   ```bash
   python projem/market_data.py validate tahmin_verisi.db --status durum.json
   ```

5. Ayrıntılı günlük: çalışma sayfasında **Artifacts → model-jobs-log-…** (30 gün saklanır).

## Çıkış kodları ve hata durumları

`run_market_jobs.py`:

| Kod | Anlam | Yayın |
|---|---|---|
| 0 | Tüm işler başarılı | Evet (veri değişmediyse commit atılmaz) |
| 3 | Kısmi: bir iş başarılı, diğeri başarısız | Başarılı işin verisi yayınlanır, çalışma kırmızı görünür |
| 1 | Hiçbir iş başarılı olmadı / doğrulama hatası | **Hayır** |
| 2 | Kullanım hatası (DB yok vb.) | Hayır |

Bir iş ancak gerçekten veri ürettiyse başarılı sayılır: haftalık için bugünün tarihli
en az 15 hisse tahmini, aylık için en az 15 hissede güncellenmiş beklenen getiri.
Böylece yfinance GitHub IP'lerinden boş döndüğünde boş veri yayınlanmaz.

## Sorun giderme

- **"tahmin-verisi dalı bulunamadı"** — Seed adımlarını uygulayın.
- **"haftalık iş hiç tahmin üretmedi" / "yalnızca N hisse"** — yfinance GitHub'dan veri
  çekemedi (geçici engel/limit olabilir). Bir süre sonra **Run workflow** ile tekrar
  deneyin. Veri yayınlanmadığı için uygulamadaki son veri bozulmaz.
- **Kısmi başarı (kod 3)** — Genelde aylık işte veri indirme sorunu. `monthly` ile tekrar
  çalıştırın.
- **Push reddedildi** — Dal bu sırada başka biri tarafından güncellendiyse iş bir kez
  rebase ile tekrar dener (bu çalışmanın dosyaları kazanır). Yine olmazsa tekrar çalıştırın.
- **Süre aşımı (60 dk)** — LSTM modelleri 30 günden eskiyse yeniden eğitilir; eğitilen
  modeller Actions önbelleğinde saklanır, sonraki çalışmalar daha hızlıdır.
- **Doğrulama hatası (yasak/bilinmeyen tablo)** — Yayın bilinçli olarak durdurulur. Yeni
  bir tablo piyasa verisine eklenecekse `market_data.MARKET_TABLES` güncellenmelidir.
- **Bilgisayarda da haftalık işi çalıştırdım** — Sorun değil; birleştirme UNIQUE anahtarlara
  göre yapılır. Ancak aynı gün hem yerelde hem GitHub'da çalıştırılırsa saat damgaları farklı
  olduğu için o gün için iki tahmin seti oluşabilir; Cuma günleri yerel çalıştırmayı kapatın
  (`run_weekly_forecast.bat` zamanlayıcısı).

## Yerelde iş akışını taklit etmek

```bash
cd projem
cp ../../tahmin-seed/tahmin_verisi.db /tmp/work.db
MPT_DB_PATH=/tmp/work.db MPT_LEGACY_DB_PATH=/yok MPT_SKIP_LEADERBOARD=1 LOG_TO_FILE=0 \
  python scripts/run_market_jobs.py --db /tmp/work.db --job weekly --out ../../tahmin-seed
```

Gerçek veritabanını `--db` olarak vermeyin; iş akışı her zaman seed'in bir kopyasıyla çalışır.
