-- Gün 16: Kafka consumer'ın yazdığı dakikalık fiyatlar + pencere bazlı hareketli ortalama görünümü.
-- Tekrar çalıştırılabilir. Anahtar (symbol, ts, source): consumer at-least-once çalıştığı için aynı mesaj iki kez
-- gelirse ON CONFLICT DO NOTHING ile çoğalmaz.
CREATE TABLE IF NOT EXISTS streaming.intraday_prices (
    symbol      TEXT             NOT NULL,
    ts          TIMESTAMPTZ      NOT NULL,                  -- kaynağın fiyat zaman damgası (UTC)
    kind        TEXT             NOT NULL CHECK (kind IN ('fx', 'stock', 'index', 'gold')),
    price       DOUBLE PRECISION NOT NULL CHECK (price > 0),
    currency    TEXT             NOT NULL,
    source      TEXT             NOT NULL,                  -- yfinance | simulated
    ingested_at TIMESTAMPTZ      NOT NULL DEFAULT now(),
    PRIMARY KEY (symbol, ts, source)
);
CREATE INDEX IF NOT EXISTS ix_intraday_ts ON streaming.intraday_prices (ts DESC);

-- Zaman penceresi bazlı hareketli ortalama (satır sayısı değil süre): son 5 ve 15 dakika, sembol başına.
-- Simülasyon ve gerçek veri birbirine karışmasın diye kaynak bazında hesaplanır.
CREATE OR REPLACE VIEW streaming.intraday_moving_avg AS
SELECT
    symbol, source, ts, kind, price, currency,
    avg(price) OVER w5  AS ma_5m,
    avg(price) OVER w15 AS ma_15m,
    count(*)   OVER w15 AS n_15m
FROM streaming.intraday_prices
WINDOW w5  AS (PARTITION BY symbol, source ORDER BY ts RANGE BETWEEN INTERVAL '5 minutes' PRECEDING AND CURRENT ROW),
       w15 AS (PARTITION BY symbol, source ORDER BY ts RANGE BETWEEN INTERVAL '15 minutes' PRECEDING AND CURRENT ROW);

-- Her sembolün en son fiyatı ve ortalamaları (canlı akış paneli için, Gün 19)
CREATE OR REPLACE VIEW streaming.latest_intraday AS
SELECT DISTINCT ON (symbol, source) symbol, source, ts, kind, price, currency, ma_5m, ma_15m, n_15m
FROM streaming.intraday_moving_avg
ORDER BY symbol, source, ts DESC;
