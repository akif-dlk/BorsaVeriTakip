"""Döviz çekici: USD/TRY ve EUR/TRY günlük kurlarını çekip raw.fx_rates tablosuna yükler.

Kaynaklar:
- yfinance (varsayılan, anahtarsız): USDTRY=X, EURTRY=X günlük OHLC.
- TCMB EVDS (opsiyonel): EVDS_API_KEY doluysa gösterge döviz alış kuru ikinci kaynak olarak eklenir.

Kullanım:
    python -m bvt.fetch_fx                     # son 30 gün
    python -m bvt.fetch_fx --start 2020-01-01  # geçmiş yükleme
    python -m bvt.fetch_fx --days 7 --dry-run  # DB'ye yazmadan önizleme
"""
from __future__ import annotations

import argparse
import logging
import os
import sys
from datetime import date

import pandas as pd
import requests
import yfinance as yf  # noqa: F401 - testler `fetch_fx.yf.download`'ı yamalar

from bvt import config
from bvt import fetch_common as common
from bvt.fetch_common import FetchError
from bvt.logging_setup import setup_logging
from bvt.raw_loader import FX_RATES, LoadResult, load_frame
from bvt.retry import TRANSIENT_ERRORS, retry

log = logging.getLogger("bvt.fetch_fx")

COLUMNS = list(FX_RATES.columns)  # pair, rate_date, source, open, high, low, close

# EVDS seri kodları: gösterge döviz alış kuru
EVDS_SERIES = {"USDTRY": "TP.DK.USD.A", "EURTRY": "TP.DK.EUR.A"}
EVDS_DEFAULT_URL = "https://evds2.tcmb.gov.tr/service/evds/"


# --------------------------------------------------------------------------- yfinance
def parse_yf_frame(raw: pd.DataFrame, pairs: dict[str, str]) -> pd.DataFrame:
    """yf.download çıktısını (ticker, alan) MultiIndex sütunlarından uzun biçime çevirir."""
    frames = []
    for pair, ticker in pairs.items():
        sub = common.ticker_frame(raw, ticker)
        if sub is None:
            log.warning("%s (%s) yanıtta yok", pair, ticker)
            continue
        out = pd.DataFrame(
            {
                "pair": pair,
                "rate_date": pd.to_datetime(sub.index).date,
                "source": "yfinance",
                **{c: sub.get(c) for c in common.OHLC},
            }
        )
        frames.append(out.reset_index(drop=True))
    return common.concat_or_empty(frames, COLUMNS)[COLUMNS]


def fetch_yfinance(start: date, end: date, pairs: dict[str, str] | None = None) -> pd.DataFrame:
    pairs = pairs or config.FX_PAIRS
    df = clean(parse_yf_frame(common.download_daily(list(pairs.values()), start, end), pairs))
    missing = set(pairs) - set(df["pair"])
    if missing:
        # Hafta sonu/tatil aralığında boş gelmesi normal; tamamen boşsa yine de uyar.
        log.warning("yfinance: %s için %s..%s aralığında veri yok", sorted(missing), start, end)
    return df


# --------------------------------------------------------------------------- EVDS
@retry(attempts=3, base_delay=2.0, exceptions=(FetchError, *TRANSIENT_ERRORS))
def _get_evds(url: str, api_key: str) -> dict:
    # EVDS anahtarı URL'de değil, `key` başlığında gönderilir (anahtar loglara/URL'lere sızmasın).
    resp = requests.get(url, headers={"key": api_key}, timeout=30)
    if resp.status_code == 429 or resp.status_code >= 500:
        raise FetchError(f"EVDS HTTP {resp.status_code}")
    resp.raise_for_status()
    try:
        return resp.json()
    except ValueError as exc:  # anahtar hatalıysa EVDS HTML döndürebilir
        raise FetchError("EVDS JSON olmayan yanıt döndü (API anahtarını kontrol edin)") from exc


def parse_evds(payload: dict, series: dict[str, str] = EVDS_SERIES) -> pd.DataFrame:
    rows = []
    for item in payload.get("items", []):
        rate_date = pd.to_datetime(item.get("Tarih"), format="%d-%m-%Y", errors="coerce")
        if pd.isna(rate_date):
            continue
        for pair, code in series.items():
            value = item.get(code.replace(".", "_"))
            if value in (None, "", "null"):
                continue  # hafta sonu / resmi tatil
            rows.append({"pair": pair, "rate_date": rate_date.date(), "source": "evds",
                         "open": None, "high": None, "low": None, "close": float(value)})
    return pd.DataFrame(rows, columns=COLUMNS)


def fetch_evds(start: date, end: date, api_key: str) -> pd.DataFrame:
    # Boş değişken (.env.example ve docker-compose'da `EVDS_BASE_URL=`) varsayılan adrese düşer.
    base = (os.getenv("EVDS_BASE_URL") or EVDS_DEFAULT_URL).rstrip("/") + "/"
    url = (f"{base}series={'-'.join(EVDS_SERIES.values())}"
           f"&startDate={start:%d-%m-%Y}&endDate={end:%d-%m-%Y}&type=json")
    return clean(parse_evds(_get_evds(url, api_key)))


# --------------------------------------------------------------------------- doğrulama
def clean(df: pd.DataFrame) -> pd.DataFrame:
    """Geçersiz satırları atar (ortak kurallar: bvt.fetch_common.clean_ohlc)."""
    return common.clean_ohlc(df, ["pair", "rate_date", "source"], sort_by=["source", "pair", "rate_date"],
                             logger=log)


# --------------------------------------------------------------------------- yükleme
def load(conn, df: pd.DataFrame) -> LoadResult:
    """Satırları raw.fx_rates'e idempotent upsert eder (bkz. bvt.raw_loader); tekrar çalışmada kopya oluşmaz."""
    return load_frame(conn, FX_RATES, df)


# --------------------------------------------------------------------------- orkestrasyon
def fetch_all(start: date, end: date, evds_key: str | None = None) -> pd.DataFrame:
    """yfinance zorunlu, EVDS opsiyonel. EVDS hatası çalışmayı düşürmez, sadece loglanır."""
    if start > end:
        raise ValueError(f"start ({start}) end'den ({end}) sonra olamaz")
    frames = [fetch_yfinance(start, end)]
    if evds_key:
        try:
            frames.append(fetch_evds(start, end, evds_key))
        except Exception as exc:  # noqa: BLE001 - opsiyonel kaynak
            log.warning("EVDS atlandı: %s", exc)
    return common.concat_or_empty(frames, COLUMNS)


def run(start: date, end: date, dry_run: bool = False) -> int:
    df = fetch_all(start, end, os.getenv("EVDS_API_KEY") or None)
    log.info("%d satır çekildi (%s..%s): %s", len(df), start, end,
             df.groupby(["source", "pair"]).size().to_dict() if not df.empty else {})
    if dry_run:
        print(df.to_string(index=False))
        return len(df)

    result = common.tracked_load("fx", FX_RATES, start, end, [df])
    log.info("raw.fx_rates: %s", result)
    return result.total


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="USD/TRY ve EUR/TRY günlük kurlarını çeker.")
    common.add_window_args(p)
    return common.resolve_window(p, p.parse_args(argv))


def main(argv: list[str] | None = None) -> int:
    setup_logging()
    args = parse_args(argv)
    try:
        run(args.start, args.end, args.dry_run)
    except Exception as exc:  # noqa: BLE001
        log.error("Döviz çekimi başarısız: %s", exc)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
