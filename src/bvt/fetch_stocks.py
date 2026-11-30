"""BIST hisse çekici: config.BIST_TICKERS + BIST 100 (XU100.IS) günlük fiyatlarını raw.stock_prices'a yükler.

Kaynak: yfinance (anahtarsız, ~15 dk gecikmeli). Tüm semboller tek istekte toplu indirilir. Uzun geçmiş
yüklemelerinde (backfill) aralık parçalara bölünür; her parça ayrı istekle çekilip hemen yüklenir, parçalar
arasında kısa bekleme yapılır (rate limit dostu, yarıda kesilirse yüklenen kısım kaybolmaz).

Kullanım:
    python -m bvt.fetch_stocks                          # son 30 gün
    python -m bvt.fetch_stocks --start 2018-01-01       # geçmiş yükleme (parça parça)
    python -m bvt.fetch_stocks --symbols THYAO GARAN    # yalnızca seçili semboller
    python -m bvt.fetch_stocks --days 7 --dry-run       # DB'ye yazmadan önizleme
"""
from __future__ import annotations

import argparse
import logging
import sys
import time
from collections.abc import Iterator
from datetime import date

import pandas as pd
import yfinance as yf  # noqa: F401 - testler `fetch_stocks.yf.download`'ı yamalar

from bvt import config, dates
from bvt import fetch_common as common
from bvt.fetch_common import CHUNK_DAYS, CHUNK_PAUSE, FetchError  # noqa: F401 - geriye dönük uyumlu API
from bvt.logging_setup import setup_logging
from bvt.raw_loader import STOCK_PRICES, LoadResult, load_frame

log = logging.getLogger("bvt.fetch_stocks")

COLUMNS = list(STOCK_PRICES.columns)
PRICE_COLUMNS = ["open", "high", "low", "close", "adj_close"]
KEY = ["symbol", "price_date", "source"]


def symbol_of(ticker: str) -> str:
    """`THYAO.IS` -> `THYAO` (raw tablodaki sembol biçimi)."""
    return ticker.upper().removesuffix(".IS")


def default_tickers() -> dict[str, str]:
    """İzlenen tüm BIST sembolleri: {sembol: yfinance ticker}, endeks dahil."""
    tickers = [*config.BIST_TICKERS, config.BIST_INDEX]
    return {symbol_of(t): t for t in tickers}


def select_tickers(symbols: list[str] | None) -> dict[str, str]:
    """CLI'dan gelen sembolleri doğrular. Bilinmeyen sembol varsa ValueError."""
    universe = default_tickers()
    if not symbols:
        return universe
    wanted = [symbol_of(s) for s in symbols]
    unknown = sorted(set(wanted) - set(universe))
    if unknown:
        raise ValueError(f"Bilinmeyen sembol(ler): {unknown}. Geçerli: {sorted(universe)}")
    return {s: universe[s] for s in wanted}


# --------------------------------------------------------------------------- yfinance
def parse_yf_frame(raw: pd.DataFrame, tickers: dict[str, str]) -> pd.DataFrame:
    """yf.download çıktısını (ticker, alan) MultiIndex sütunlarından uzun biçime çevirir."""
    frames = []
    for symbol, ticker in tickers.items():
        sub = common.ticker_frame(raw, ticker)
        if sub is None:
            log.warning("%s (%s) yanıtta yok", symbol, ticker)
            continue
        out = pd.DataFrame(
            {
                "symbol": symbol,
                "price_date": pd.to_datetime(sub.index).date,
                "source": "yfinance",
                **{c: sub.get(c) for c in [*PRICE_COLUMNS, "volume"]},
            }
        )
        frames.append(out.reset_index(drop=True))
    return common.concat_or_empty(frames, COLUMNS)[COLUMNS]


def clean(df: pd.DataFrame) -> pd.DataFrame:
    """Geçersiz satırları atar ve tipleri DB'ye hazırlar.

    Ortak kurallar `bvt.fetch_common.clean_ohlc`'dedir (boş/negatif kapanış, high < low, tekrar).
    Hisseye özgü: negatif hacim NULL yapılır, hacim BIGINT için Python int'e çevrilir.
    """
    if df.empty:
        return df
    df = df.copy()
    df["volume"] = pd.to_numeric(df["volume"], errors="coerce")
    neg_vol = df["volume"] < 0
    if neg_vol.any():
        log.warning("%d satırda negatif hacim; NULL yapıldı", int(neg_vol.sum()))
        df.loc[neg_vol, "volume"] = None
    df = common.clean_ohlc(df, KEY, numeric=PRICE_COLUMNS, sort_by=["source", "symbol", "price_date"], logger=log)
    # object dtype korunmazsa pandas None'ı tekrar NaN'a çevirir.
    df["volume"] = pd.Series([None if v is None else int(v) for v in df["volume"]], index=df.index, dtype=object)
    return df


def fetch_range(start: date, end: date, tickers: dict[str, str] | None = None) -> pd.DataFrame:
    """Tek toplu istekle [start, end] aralığını çeker ve temizler."""
    tickers = tickers or default_tickers()
    df = clean(parse_yf_frame(common.download_daily(list(tickers.values()), start, end), tickers))
    missing = set(tickers) - set(df["symbol"]) if not df.empty else set(tickers)
    if missing:
        log.warning("yfinance: %s için %s..%s aralığında veri yok", sorted(missing), start, end)
    return df


def chunk_ranges(start: date, end: date, chunk_days: int = CHUNK_DAYS) -> Iterator[tuple[date, date]]:
    """[start, end] aralığını en fazla `chunk_days` günlük parçalara böler (bkz. bvt.dates.chunk_ranges)."""
    return dates.chunk_ranges(start, end, chunk_days)


# --------------------------------------------------------------------------- yükleme
def load(conn, df: pd.DataFrame) -> LoadResult:
    """Satırları raw.stock_prices'a idempotent upsert eder (bkz. bvt.raw_loader); tekrar çalışmada kopya oluşmaz."""
    return load_frame(conn, STOCK_PRICES, df)


# --------------------------------------------------------------------------- orkestrasyon
def iter_chunks(start: date, end: date, tickers: dict[str, str], chunk_days: int = CHUNK_DAYS,
                pause: float = CHUNK_PAUSE, sleep=time.sleep) -> Iterator[pd.DataFrame]:
    """Her parçayı çekip temiz DataFrame olarak verir. Tamamen boş kısa parça (ör. tatil haftası) atlanır."""
    return common.iter_chunks(start, end, lambda s, e: fetch_range(s, e, tickers), chunk_days, pause, sleep,
                              logger=log)


def run(start: date, end: date, symbols: list[str] | None = None, dry_run: bool = False,
        chunk_days: int = CHUNK_DAYS) -> int:
    tickers = select_tickers(symbols)
    chunks = iter_chunks(start, end, tickers, chunk_days)
    if dry_run:
        return common.print_dry_run(common.concat_or_empty(chunks, COLUMNS), "symbol", log)
    total = common.tracked_load("stocks", STOCK_PRICES, start, end, chunks)
    log.info("raw.stock_prices: %s (%d sembol)", total, len(tickers))
    return total.total


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="BIST hisseleri ve BIST 100 günlük fiyatlarını çeker.")
    common.add_window_args(p, chunk_days=CHUNK_DAYS)
    p.add_argument("--symbols", nargs="+", help="Yalnızca bu semboller (ör. THYAO XU100); varsayılan: hepsi")
    return common.resolve_window(p, p.parse_args(argv))


def main(argv: list[str] | None = None) -> int:
    setup_logging()
    args = parse_args(argv)
    try:
        run(args.start, args.end, args.symbols, args.dry_run, args.chunk_days)
    except Exception as exc:  # noqa: BLE001
        log.error("Hisse çekimi başarısız: %s", exc)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
