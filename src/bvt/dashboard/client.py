"""REST API istemcisi: arayüz veritabanına doğrudan bağlanmaz, yalnızca `bvt.api` uç noktalarını kullanır.

Adres `BVT_API_URL` ortam değişkeninden okunur (varsayılan http://localhost:8000; compose içinde http://api:8000).
Ağ hataları ve 5xx yanıtları kısa üstel beklemeyle yeniden denenir; 4xx hemen `ApiError` olur.
"""
from __future__ import annotations

import logging
import os
from datetime import date

import pandas as pd
import requests

from bvt.retry import retry_call

log = logging.getLogger("bvt.dashboard")

DEFAULT_API_URL = "http://localhost:8000"
MAX_LIMIT = 5000  # bvt.api.MAX_LIMIT ile aynı

PRICE_COLUMNS = ["instrument_code", "price_date", "asset_class", "currency", "source", "open", "high", "low",
                 "close", "adj_close", "volume", "has_valid_ohlc"]
INDICATOR_COLUMNS = ["instrument_code", "price_date", "asset_class", "adj_close", "sma_20", "sma_50", "sma_200",
                     "ema_12", "ema_26", "rsi_14", "rsi_zone", "volatility_20d"]
CORRELATION_COLUMNS = ["instrument_a", "instrument_b", "asset_class_a", "asset_class_b", "price_date", "window",
                       "correlation"]
INTRADAY_COLUMNS = ["symbol", "source", "ts", "kind", "price", "currency", "ma_5m", "ma_15m", "n_15m"]
INSTRUMENT_COLUMNS = ["instrument_code", "instrument_name", "asset_class", "currency", "first_price_date",
                      "last_price_date"]


class ApiError(RuntimeError):
    """API'den kullanıcıya gösterilebilir bir hata (mesaj Türkçe, iç ayrıntı içermez)."""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


class _ServerError(requests.RequestException):
    """5xx: yeniden denenecek geçici sunucu hatası."""


def api_url() -> str:
    return (os.getenv("BVT_API_URL") or DEFAULT_API_URL).rstrip("/")


class ApiClient:
    def __init__(self, base_url: str | None = None, timeout: float = 10.0, attempts: int = 3,
                 session: requests.Session | None = None, sleep=None):
        self.base_url = (base_url or api_url()).rstrip("/")
        self.timeout = timeout
        self.attempts = attempts
        self.session = session or requests.Session()
        self._sleep = sleep

    # --- düşük seviye ---------------------------------------------------------------------------------------

    def _get_once(self, path: str, params: dict) -> requests.Response:
        resp = self.session.get(f"{self.base_url}{path}", params=params, timeout=self.timeout)
        if resp.status_code >= 500:
            raise _ServerError(f"HTTP {resp.status_code}", response=resp)
        return resp

    def get_json(self, path: str, **params) -> list | dict:
        params = {k: (v.isoformat() if isinstance(v, date) else v) for k, v in params.items() if v is not None}
        try:
            resp = retry_call(self._get_once, path, params, attempts=self.attempts, base_delay=0.5, max_delay=4.0,
                              exceptions=(requests.ConnectionError, requests.Timeout, _ServerError),
                              sleep=self._sleep)
        except _ServerError as exc:
            status = exc.response.status_code if exc.response is not None else None
            msg = "Veritabanına ulaşılamıyor" if status == 503 else f"API sunucu hatası (HTTP {status})"
            raise ApiError(msg, status) from exc
        except (requests.ConnectionError, requests.Timeout) as exc:
            raise ApiError(f"API'ye ulaşılamıyor: {self.base_url}") from exc
        if resp.status_code >= 400:
            raise ApiError(_detail(resp), resp.status_code)
        return resp.json()

    # --- uç noktalar ----------------------------------------------------------------------------------------

    def health(self) -> bool:
        try:
            return self.get_json("/health").get("status") == "ok"
        except ApiError:
            return False

    def instruments(self, asset_class: str | None = None) -> pd.DataFrame:
        df = pd.DataFrame(self.get_json("/instruments", asset_class=asset_class), columns=INSTRUMENT_COLUMNS)
        for col in ("first_price_date", "last_price_date"):
            df[col] = pd.to_datetime(df[col]).dt.date
        return df

    def prices(self, instrument: str, start: date | None = None, end: date | None = None,
               limit: int = MAX_LIMIT) -> pd.DataFrame:
        rows = self.get_json("/prices", instrument=instrument, start=start, end=end, limit=limit)
        return to_frame(rows, PRICE_COLUMNS)

    def indicators(self, instrument: str, start: date | None = None, end: date | None = None,
                   limit: int = MAX_LIMIT) -> pd.DataFrame:
        rows = self.get_json("/indicators", instrument=instrument, start=start, end=end, limit=limit)
        return to_frame(rows, INDICATOR_COLUMNS)

    def correlations(self, window: int = 60) -> pd.DataFrame:
        """Son güne ait tüm çiftler (ısı haritası)."""
        df = pd.DataFrame(self.get_json("/correlations", window=window, limit=MAX_LIMIT), columns=CORRELATION_COLUMNS)
        df["price_date"] = pd.to_datetime(df["price_date"])
        df["correlation"] = pd.to_numeric(df["correlation"], errors="coerce").astype(float)
        return df

    def intraday_latest(self, source: str | None = None) -> pd.DataFrame:
        return _intraday_frame(self.get_json("/intraday/latest", source=source))

    def intraday(self, symbol: str, minutes: int = 120, source: str | None = None) -> pd.DataFrame:
        return _intraday_frame(self.get_json("/intraday", symbol=symbol, minutes=minutes, source=source))

    def pipeline_health(self) -> dict:
        return self.get_json("/pipeline/health")


def _intraday_frame(rows: list[dict]) -> pd.DataFrame:
    df = pd.DataFrame(rows, columns=INTRADAY_COLUMNS)
    df["ts"] = pd.to_datetime(df["ts"], utc=True)
    for col in ("price", "ma_5m", "ma_15m"):
        df[col] = pd.to_numeric(df[col], errors="coerce").astype(float)
    return df.sort_values(["ts", "symbol"]).reset_index(drop=True)


def _detail(resp: requests.Response) -> str:
    try:
        detail = resp.json().get("detail")
    except ValueError:
        detail = None
    if isinstance(detail, list):  # FastAPI doğrulama hatası
        detail = "; ".join(str(d.get("msg", d)) for d in detail)
    return str(detail or f"HTTP {resp.status_code}")


def to_frame(rows: list[dict], columns: list[str]) -> pd.DataFrame:
    """API satırlarını tarihe göre sıralı DataFrame'e çevirir (`price_date` → datetime64, sayılar → float)."""
    df = pd.DataFrame(rows, columns=columns)
    df["price_date"] = pd.to_datetime(df["price_date"])
    for col in ("open", "high", "low", "close", "adj_close", "volume", "sma_20", "sma_50", "sma_200", "ema_12",
                "ema_26", "rsi_14", "volatility_20d"):
        if col in df:
            df[col] = pd.to_numeric(df[col], errors="coerce").astype(float)
    return df.sort_values("price_date").reset_index(drop=True)
