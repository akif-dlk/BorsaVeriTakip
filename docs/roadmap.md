# Yol haritası

## Hafta 1: Temel ve veri çekimi
- [x] Gün 1: Repo yapısı, mimari taslağı, docker-compose ile PostgreSQL, kaynak seçimi
- [x] Gün 2: Döviz çekici (USD/TRY, EUR/TRY), hata yönetimi → `fetch_fx.py`
- [x] Gün 3: BIST hisse çekici (8 hisse + BIST100), geçmiş veri → `fetch_stocks.py`
- [x] Gün 4: Altın çekici, gram altın hesabı → `fetch_gold.py`
- [x] Gün 5: Raw şema, idempotent upsert → `raw_loader.py`
- [x] Gün 6: Airflow kurulumu, günlük DAG → `bvt_daily_prices`
- [x] Gün 7: Retry, loglama, backfill, tatil boşlukları

## Hafta 2: Dönüşüm ve modelleme
- [x] Gün 8: dbt kurulumu, `stg_*` modelleri
- [x] Gün 9: `dim_instrument`, `dim_date`, `fact_daily_prices`
- [x] Gün 10: SMA, EMA, RSI, volatilite → `mart_indicators`
- [x] Gün 11: Getiriler, haftalık/aylık özet → `mart_correlations`
- [x] Gün 12: dbt testleri, anormal fiyat tespiti → `mart_price_anomalies`, test raporu
- [x] Gün 13: Telegram/e-posta alarmı → `bvt.alerts`, `check_alerts` görevi, `ops.alerts`
- [x] Gün 14: Refactor (`fetch_common`), ruff lint kuralları, birim testleri

## Hafta 3: Streaming, API, UI
- [x] Gün 15: Redpanda + producer → `stream_producer.py`, `streaming` compose profili
- [x] Gün 16: Consumer → `intraday_prices`, pencere ortalaması
- [x] Gün 17: FastAPI `/prices`, `/indicators`, `/correlations`, Swagger → `api.py`, `api` compose profili
- [x] Gün 18: Streamlit grafikleri → `bvt.dashboard` (mum/çizgi, sekmeler, karşılaştırma), `ui` compose profili
- [x] Gün 19: Gösterge katmanları (SMA/EMA, RSI), korelasyon ısı haritası, canlı akış paneli, sağlık durumu → `/intraday`, `/pipeline/health`
- [ ] Gün 20: GitHub Actions CI, README, diyagram, demo
