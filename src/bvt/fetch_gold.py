"""Altın çekici: ons altın (GC=F, USD) çekip USD/TRY ile gram altını (TRY) hesaplar, raw.gold_prices'a yükler.

Gram altın = ons × USDTRY / 31.1034768 (1 troy ons = 31.1034768 g).

- Ons altın ve USD/TRY aynı toplu istekte çekilir (rate limit dostu, tek istek).
- GC=F ABD vadeli piyasası takvimine, USDTRY=X ise döviz piyasası takvimine göre işler; tarihler birebir
  örtüşmeyebilir. Her ons satırı için o günkü (yoksa en fazla FX_MAX_STALE_DAYS gün önceki) son USD/TRY
  kapanışı kullanılır. Bu nedenle istenen aralıktan FX_LOOKBACK_DAYS gün önceden itibaren çekim yapılır.
- Gram OHLC alanları onsun OHLC değerleri × aynı günün USD/TRY kapanışıyla hesaplanır (yaklaşık değer;
  gün içi kur hareketi yok sayılır). Kullanılan kur `usdtry` sütununda saklanır.
- Uzun geçmiş yüklemeleri BIST çekicisindeki gibi parçalara bölünür.

Kullanım:
    python -m bvt.fetch_gold                     # son 30 gün
    python -m bvt.fetch_gold --start 2015-01-01  # geçmiş yükleme (parça parça)
    python -m bvt.fetch_gold --days 7 --dry-run  # DB'ye yazmadan önizleme
"""
from __future__ import annotations

import argparse
import logging
import sys
import time
from collections.abc import Iterator
from datetime import date, timedelta

import pandas as pd
import yfinance as yf  # noqa: F401 - testler `fetch_gold.yf.download`'ı yamalar

from bvt import config
from bvt import fetch_common as common
from bvt.fetch_common import CHUNK_DAYS, CHUNK_PAUSE, OHLC, FetchError  # noqa: F401 - geriye dönük uyumlu API
from bvt.logging_setup import setup_logging
from bvt.raw_loader import GOLD_PRICES, LoadResult, load_frame

log = logging.getLogger("bvt.fetch_gold")

COLUMNS = list(GOLD_PRICES.columns)

OUNCE, GRAM = config.GOLD_INSTRUMENTS  # XAUUSD_OZ, XAUTRY_GRAM
USDTRY_TICKER = config.FX_PAIRS["USDTRY"]

# Ons tarihi için en fazla kaç gün eski kur kabul edilir (uzun tatil + hafta sonu)
FX_MAX_STALE_DAYS = 4
# Aralık başındaki ons satırları için kur bulunabilsin diye geriye ek çekim
FX_LOOKBACK_DAYS = 7


# --------------------------------------------------------------------------- yfinance
def extract_ticker(raw: pd.DataFrame, ticker: str) -> pd.DataFrame:
    """Toplu yanıttan tek ticker'ın OHLC'sini tarih (tz'siz, gün başı) indeksli olarak çıkarır.

    Ticker yanıtta yoksa veya hiç geçerli kapanışı yoksa boş DataFrame döner.
    """
    sub = common.ticker_frame(raw, ticker)
    if sub is None:
        return pd.DataFrame(columns=OHLC, index=pd.DatetimeIndex([]), dtype=float)
    out = pd.DataFrame({c: pd.to_numeric(sub[c], errors="coerce") if c in sub else float("nan") for c in OHLC},
                       index=sub.index)
    idx = pd.DatetimeIndex(pd.to_datetime(out.index))
    if idx.tz is not None:
        idx = idx.tz_localize(None)
    out.index = idx.normalize()
    out = out[out["close"].notna() & (out["close"] > 0)]
    return out[~out.index.duplicated(keep="last")].sort_index()


def gram_from_ounce(ounce: pd.DataFrame, usdtry: pd.Series, max_stale_days: int = FX_MAX_STALE_DAYS) -> pd.DataFrame:
    """Ons OHLC (USD) + USD/TRY kapanış serisinden gram altın OHLC (TRY) üretir.

    Her ons tarihi için o tarihteki ya da en fazla `max_stale_days` gün önceki son kur kullanılır; uygun kur
    yoksa o gün için gram satırı üretilmez. Dönen DataFrame: indeks tarih, sütunlar OHLC + `usdtry`.
    """
    if ounce.empty or usdtry.empty:
        return pd.DataFrame(columns=[*OHLC, "usdtry"])
    left = ounce.rename_axis("dt").reset_index()
    right = usdtry.dropna().sort_index().rename("usdtry").rename_axis("dt").reset_index()
    merged = pd.merge_asof(left.sort_values("dt"), right, on="dt", direction="backward",
                           tolerance=pd.Timedelta(days=max_stale_days))
    missing = merged["usdtry"].isna()
    if missing.any():
        log.warning("%d ons günü için güncel USD/TRY yok; gram altın hesaplanmadı: %s", int(missing.sum()),
                    [d.date().isoformat() for d in merged.loc[missing, "dt"]][:5])
    merged = merged[~missing].set_index("dt")
    factor = merged["usdtry"] / config.TROY_OUNCE_GRAMS
    gram = merged[OHLC].mul(factor, axis=0)
    gram["usdtry"] = merged["usdtry"]
    return gram


def build_rows(ounce: pd.DataFrame, usdtry: pd.Series, start: date, end: date) -> pd.DataFrame:
    """Ons ve gram satırlarını raw.gold_prices biçiminde (uzun) birleştirir, [start, end] dışını atar."""
    gram = gram_from_ounce(ounce, usdtry)

    def to_long(frame: pd.DataFrame, instrument: str, source: str, currency: str) -> pd.DataFrame:
        if frame.empty:
            return pd.DataFrame(columns=COLUMNS)
        return pd.DataFrame(
            {
                "instrument": instrument,
                "price_date": frame.index.date,
                "source": source,
                "currency": currency,
                **{c: frame[c].to_numpy(dtype=float) for c in OHLC},
                # Ons satırlarında kur yok; tüm-NaN sütun concat uyarısı vermesin diye object dtype
                "usdtry": frame["usdtry"].to_numpy(dtype=float) if "usdtry" in frame
                else pd.Series([None] * len(frame), dtype=object),
            }
        )

    frames = [f for f in (to_long(ounce, OUNCE, "yfinance", "USD"), to_long(gram, GRAM, "derived", "TRY"))
              if not f.empty]
    if not frames:
        return pd.DataFrame(columns=COLUMNS)
    df = pd.concat([f.astype({"usdtry": object}) for f in frames], ignore_index=True)[COLUMNS]
    return df[(df["price_date"] >= start) & (df["price_date"] <= end)].reset_index(drop=True)


def clean(df: pd.DataFrame) -> pd.DataFrame:
    """Geçersiz satırları atar ve tipleri DB'ye hazırlar (ortak kurallar: bvt.fetch_common.clean_ohlc)."""
    return common.clean_ohlc(df, ["instrument", "price_date", "source"], numeric=[*OHLC, "usdtry"],
                             sort_by=["instrument", "price_date"], logger=log)


def fetch_range(start: date, end: date) -> pd.DataFrame:
    """[start, end] için ons + gram altını tek toplu istekle çekip temizler.

    Ons altın yoksa FetchError (retry/atlama kararı çağırana kalır). USD/TRY yoksa yalnızca ons satırları döner.
    """
    if start > end:
        raise ValueError(f"start ({start}) end'den ({end}) sonra olamaz")
    raw = common.download_daily([config.GOLD_OUNCE, USDTRY_TICKER], start - timedelta(days=FX_LOOKBACK_DAYS), end)
    ounce = extract_ticker(raw, config.GOLD_OUNCE)
    ounce = ounce[(ounce.index >= pd.Timestamp(start)) & (ounce.index <= pd.Timestamp(end))]
    if ounce.empty:
        raise FetchError(f"{config.GOLD_OUNCE} için {start}..{end} aralığında veri yok")
    usdtry = extract_ticker(raw, USDTRY_TICKER)["close"]
    if usdtry.empty:
        log.warning("%s yanıtta yok; gram altın bu çalışmada hesaplanmadı", USDTRY_TICKER)
    return clean(build_rows(ounce, usdtry, start, end))


# --------------------------------------------------------------------------- yükleme
def load(conn, df: pd.DataFrame) -> LoadResult:
    """Satırları raw.gold_prices'a idempotent upsert eder (bkz. bvt.raw_loader); tekrar çalışmada kopya oluşmaz."""
    return load_frame(conn, GOLD_PRICES, df)


# --------------------------------------------------------------------------- orkestrasyon
def iter_chunks(start: date, end: date, chunk_days: int = CHUNK_DAYS, pause: float = CHUNK_PAUSE,
                sleep=time.sleep) -> Iterator[pd.DataFrame]:
    """Her parçayı çekip temiz DataFrame olarak verir. Kısa ve tamamen boş parça (hafta sonu/tatil) atlanır."""
    return common.iter_chunks(start, end, fetch_range, chunk_days, pause, sleep, logger=log)


def run(start: date, end: date, dry_run: bool = False, chunk_days: int = CHUNK_DAYS) -> int:
    chunks = iter_chunks(start, end, chunk_days)
    if dry_run:
        return common.print_dry_run(common.concat_or_empty(chunks, COLUMNS), "instrument", log)
    total = common.tracked_load("gold", GOLD_PRICES, start, end, chunks)
    log.info("raw.gold_prices: %s", total)
    return total.total


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Ons altın (USD) ve gram altın (TRY) günlük fiyatlarını çeker.")
    common.add_window_args(p, chunk_days=CHUNK_DAYS)
    return common.resolve_window(p, p.parse_args(argv))


def main(argv: list[str] | None = None) -> int:
    setup_logging()
    args = parse_args(argv)
    try:
        run(args.start, args.end, args.dry_run, args.chunk_days)
    except Exception as exc:  # noqa: BLE001
        log.error("Altın çekimi başarısız: %s", exc)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
