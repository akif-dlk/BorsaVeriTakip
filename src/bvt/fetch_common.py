"""Üç çekicinin (döviz, hisse, altın) ortak yapı taşları.

Gün 2-4'te her çekici kendi kopyasını taşıyordu; davranış aynı kalacak şekilde buraya toplandı:

- `FetchError`: kaynaktan beklenen veri gelmediğinde fırlatılır; `retry` bunu geçici hata sayar.
- `download_daily`: yfinance'ten tek toplu istekle günlük OHLC (üstel bekleme ile yeniden deneme).
- `ticker_frame`: toplu yanıttan tek ticker'ın sütunlarını (küçük harf, `adj_close` biçiminde) çıkarır.
- `clean_ohlc`: ortak doğrulama kuralları (boş/negatif kapanış, high < low, tekrar, NaN -> NULL).
- `iter_chunks`: uzun aralığı parça parça çeker; kısa ve tamamen boş parçayı (hafta sonu/tatil) atlar.
- `tracked_load`: parçaları raw tabloya yükler ve çalışmayı `ops.pipeline_runs`'a kaydeder.
- `add_window_args` / `resolve_window` / `print_dry_run`: CLI ortak kısımları.
"""
from __future__ import annotations

import argparse
import logging
import time
from collections.abc import Callable, Iterable, Iterator, Sequence
from datetime import date, timedelta

import pandas as pd
import yfinance as yf

from bvt import dates
from bvt.raw_loader import LoadResult, RawTable, load_frame
from bvt.retry import TRANSIENT_ERRORS, retry

log = logging.getLogger("bvt.fetch_common")

OHLC = ["open", "high", "low", "close"]

# Backfill parça boyutu (gün) ve parçalar arası bekleme (sn)
CHUNK_DAYS = 365
CHUNK_PAUSE = 1.5
# Bu süreden kısa ve tamamen boş bir parça hata değil, işlem olmayan günlerdir (hafta sonu/tatil).
SHORT_CHUNK_DAYS = 7


class FetchError(RuntimeError):
    """Kaynaktan beklenen veri gelmediğinde fırlatılır (retry'ı tetikler)."""


# --------------------------------------------------------------------------- yfinance
@retry(attempts=4, base_delay=2.0, exceptions=(FetchError, *TRANSIENT_ERRORS))
def download_daily(tickers: Sequence[str], start: date, end: date) -> pd.DataFrame:
    """[start, end] (uçlar dahil) günlük OHLC'yi tek istekte çeker. Boş yanıt FetchError (yeniden denenir)."""
    raw = yf.download(
        list(tickers),
        start=start.isoformat(),
        end=(end + timedelta(days=1)).isoformat(),  # yfinance'te `end` hariçtir
        interval="1d",
        group_by="ticker",
        auto_adjust=False,  # hem ham close hem adj_close gelsin
        actions=False,
        progress=False,
        threads=False,
    )
    if raw is None or raw.empty:
        raise FetchError(f"yfinance boş veri döndü: {list(tickers)}")
    return raw


def normalize_column(name) -> str:
    """`Adj Close` -> `adj_close`."""
    return str(name).lower().replace(" ", "_")


def ticker_frame(raw: pd.DataFrame, ticker: str) -> pd.DataFrame | None:
    """Toplu yanıttan tek ticker'ın sütunlarını döndürür; ticker yanıtta yoksa None.

    yfinance birden çok ticker'da (ticker, alan) MultiIndex, tek ticker'da düz sütun döndürebilir.
    """
    if isinstance(raw.columns, pd.MultiIndex):
        if ticker not in raw.columns.get_level_values(0):
            return None
        sub = raw[ticker]
    else:
        sub = raw
    return sub.rename(columns=normalize_column)


# --------------------------------------------------------------------------- doğrulama
def clean_ohlc(df: pd.DataFrame, key: Sequence[str], numeric: Sequence[str] = OHLC,
               sort_by: Sequence[str] | None = None, logger: logging.Logger = log) -> pd.DataFrame:
    """Üç raw tablonun ortak doğrulama kuralları.

    - `numeric` sütunlar sayıya çevrilir ve 6 haneye yuvarlanır.
    - Boş/pozitif olmayan kapanış: satır atılır (yfinance işlem olmayan günlerde NaN satır döndürebilir).
    - high < low: open/high/low boşaltılır, kapanış korunur.
    - Tekrar eden `key`: sonuncusu kalır.
    - NaN -> None (SQL NULL), satırlar `sort_by` (varsayılan `key`) sırasına dizilir.
    """
    if df.empty:
        return df
    df = df.copy()
    for col in numeric:
        df[col] = pd.to_numeric(df[col], errors="coerce").round(6)
    bad = df["close"].isna() | (df["close"] <= 0)
    if bad.any():
        logger.info("%d geçersiz satır atıldı (boş/negatif kapanış)", int(bad.sum()))
    df = df[~bad]
    inverted = df["high"].notna() & df["low"].notna() & (df["high"] < df["low"])
    if inverted.any():
        logger.warning("%d satırda high < low; OHLC alanları boşaltıldı", int(inverted.sum()))
        df.loc[inverted, ["open", "high", "low"]] = None
    df = df.drop_duplicates(subset=list(key), keep="last")
    df = df.astype(object).where(df.notna(), None)
    return df.sort_values(list(sort_by or key)).reset_index(drop=True)


def concat_or_empty(frames: Iterable[pd.DataFrame], columns: Sequence[str]) -> pd.DataFrame:
    """Boş olmayan parçaları birleştirir; hiç yoksa doğru sütunlu boş DataFrame döner."""
    frames = [f for f in frames if not f.empty]
    return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame(columns=list(columns))


# --------------------------------------------------------------------------- orkestrasyon
def iter_chunks(start: date, end: date, fetch: Callable[[date, date], pd.DataFrame],
                chunk_days: int = CHUNK_DAYS, pause: float = CHUNK_PAUSE, sleep=time.sleep,
                logger: logging.Logger = log) -> Iterator[pd.DataFrame]:
    """[start, end]'i parçalara bölüp her parçayı `fetch(s, e)` ile çeker (parçalar arası `pause` sn).

    Kısa (< SHORT_CHUNK_DAYS) parçada FetchError işlem günü olmadığı anlamına gelir ve atlanır; uzun
    parçada gerçek hatadır ve yukarı fırlatılır.
    """
    for i, (s, e) in enumerate(dates.chunk_ranges(start, end, chunk_days)):
        if i and pause:
            sleep(pause)
        try:
            df = fetch(s, e)
        except FetchError as exc:
            if (e - s).days < SHORT_CHUNK_DAYS:
                logger.info("%s..%s: işlem günü yok, atlandı (%s)", s, e, exc)
                continue
            raise
        logger.info("%s..%s: %d satır", s, e, len(df))
        yield df


def tracked_load(source: str, spec: RawTable, start: date, end: date,
                 frames: Iterable[pd.DataFrame]) -> LoadResult:
    """Parçaları `spec` tablosuna idempotent yükler; çalışmayı `ops.pipeline_runs`'a kaydeder.

    Hata olursa açık işlem geri alınır, çalışma o ana kadarki sayılarla 'failed' kapatılır ve hata yukarı
    fırlatılır (önceki parçalar zaten commit edildiğinden kalıcıdır).
    """
    from bvt.db import connect, finish_run, start_run

    total = LoadResult()
    with connect() as conn:
        run_id = start_run(conn, source, start, end)
        try:
            for df in frames:
                total += load_frame(conn, spec, df)
        except Exception as exc:
            conn.rollback()
            finish_run(conn, run_id, "failed", total, error=str(exc)[:1000])
            raise
        finish_run(conn, run_id, "success", total)
    return total


def print_dry_run(df: pd.DataFrame, group_col: str, logger: logging.Logger = log) -> int:
    """Dry-run çıktısı: tabloyu yazdırır, grup başına satır sayısını loglar."""
    print(df.to_string(index=False))
    logger.info("%d satır (dry-run): %s", len(df), df.groupby(group_col).size().to_dict() if len(df) else {})
    return len(df)


# --------------------------------------------------------------------------- CLI
def add_window_args(p: argparse.ArgumentParser, chunk_days: int | None = None) -> None:
    """--start/--end/--days/--dry-run (ve istenirse --chunk-days) seçeneklerini ekler."""
    p.add_argument("--start", type=date.fromisoformat, help="YYYY-MM-DD (varsayılan: bugün - days)")
    p.add_argument("--end", type=date.fromisoformat, default=date.today(), help="YYYY-MM-DD (dahil)")
    p.add_argument("--days", type=int, default=30, help="--start verilmezse geriye kaç gün")
    if chunk_days is not None:
        p.add_argument("--chunk-days", type=int, default=chunk_days,
                       help="Geçmiş yüklemede istek başına gün sayısı")
    p.add_argument("--dry-run", action="store_true", help="DB'ye yazma, sadece yazdır")


def resolve_window(p: argparse.ArgumentParser, args: argparse.Namespace) -> argparse.Namespace:
    """--start verilmediyse end - days; start > end ise argparse hatası (çıkış kodu 2)."""
    if args.start is None:
        args.start = args.end - timedelta(days=args.days)
    if args.start > args.end:
        p.error(f"--start ({args.start}) --end'den ({args.end}) sonra olamaz")
    return args
