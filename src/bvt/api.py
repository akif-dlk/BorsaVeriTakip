"""Salt-okunur REST API (FastAPI): dbt mart tablolarını (`marts.*`) JSON olarak sunar.

Uç noktalar (Swagger: /docs, ReDoc: /redoc, şema: /openapi.json):
    GET /health                      veritabanı erişimi
    GET /instruments                 izlenen enstrümanlar (dim_instrument)
    GET /prices?instrument=THYAO     günlük OHLCV   (marts.fact_daily_prices)
    GET /indicators?instrument=...   SMA/EMA/RSI/volatilite (marts.mart_indicators)
    GET /correlations?window=60      hareketli korelasyon (marts.mart_correlations)

Tüm sorgular parametrelidir (SQL enjeksiyonu yok), her istek salt-okunur oturumda çalışır. Zaman serisi
uç noktaları varsayılan olarak en son `limit` günü döner ve tarihe göre artan sırada verir (grafiklere hazır).
Çalıştırma: `uvicorn bvt.api:app --host 0.0.0.0 --port 8000`.
"""
from __future__ import annotations

import logging
from collections.abc import Iterator
from datetime import date
from typing import Annotated, Literal

import psycopg
from fastapi import Depends, FastAPI, HTTPException, Query
from psycopg.rows import dict_row
from pydantic import BaseModel

from bvt.db import connect

log = logging.getLogger("bvt.api")

DEFAULT_LIMIT = 500
MAX_LIMIT = 5000
CORR_WINDOWS = (60, 252)


# --- Veritabanı erişimi (testlerde `get_db` bağımlılığı değiştirilir) ---------------------------------------

class Db:
    """İnce sarmalayıcı: parametreli sorguyu sözlük satırlarına çevirir."""

    def __init__(self, conn: psycopg.Connection):
        self.conn = conn

    def query(self, sql: str, params: tuple | dict = ()) -> list[dict]:
        with self.conn.cursor(row_factory=dict_row) as cur:
            cur.execute(sql, params)
            return cur.fetchall()


def get_db() -> Iterator[Db]:
    try:
        with connect(attempts=2) as conn:
            conn.read_only = True
            yield Db(conn)
    except psycopg.OperationalError as exc:
        log.error("Veritabanına bağlanılamadı: %s", exc)
        raise HTTPException(status_code=503, detail="Veritabanına ulaşılamıyor") from exc


DbDep = Annotated[Db, Depends(get_db)]


# --- Yanıt şemaları -----------------------------------------------------------------------------------------

class Instrument(BaseModel):
    instrument_code: str
    instrument_name: str | None = None
    asset_class: str | None = None
    currency: str | None = None
    first_price_date: date | None = None
    last_price_date: date | None = None


class Price(BaseModel):
    instrument_code: str
    price_date: date
    asset_class: str
    currency: str
    source: str
    open: float | None = None
    high: float | None = None
    low: float | None = None
    close: float | None = None
    adj_close: float | None = None
    volume: float | None = None
    has_valid_ohlc: bool | None = None


class Indicator(BaseModel):
    instrument_code: str
    price_date: date
    asset_class: str
    adj_close: float | None = None
    sma_20: float | None = None
    sma_50: float | None = None
    sma_200: float | None = None
    ema_12: float | None = None
    ema_26: float | None = None
    rsi_14: float | None = None
    rsi_zone: str | None = None
    volatility_20d: float | None = None


class Correlation(BaseModel):
    instrument_a: str
    instrument_b: str
    asset_class_a: str
    asset_class_b: str
    price_date: date
    window: int
    correlation: float | None = None


class Health(BaseModel):
    status: Literal["ok"]
    database: Literal["ok"]


# --- Yardımcılar --------------------------------------------------------------------------------------------

def _code(value: str | None) -> str | None:
    return value.strip().upper() if value and value.strip() else None


def _check_range(start: date | None, end: date | None) -> None:
    if start and end and start > end:
        raise HTTPException(status_code=422, detail="start, end'den büyük olamaz")


def _ensure_instrument(db: Db, code: str) -> None:
    if not db.query("SELECT 1 FROM marts.dim_instrument WHERE instrument_code = %s", (code,)):
        raise HTTPException(status_code=404, detail=f"Bilinmeyen enstrüman: {code}")


def _series(db: Db, table: str, columns: str, instrument: str | None, start: date | None, end: date | None,
            limit: int) -> list[dict]:
    """Enstrüman zaman serisi: aralıktaki en son `limit` satırı, tarihe göre artan sırada.

    `table` ve `columns` koddaki sabitlerdir; kullanıcı girdisi yalnızca parametre olarak gider.
    """
    _check_range(start, end)
    rows = db.query(
        f"SELECT * FROM (SELECT {columns} FROM marts.{table} "
        "WHERE instrument_code = %(code)s AND (%(start)s::date IS NULL OR price_date >= %(start)s) "
        "AND (%(end)s::date IS NULL OR price_date <= %(end)s) "
        "ORDER BY price_date DESC LIMIT %(limit)s) AS t ORDER BY price_date",
        {"code": instrument, "start": start, "end": end, "limit": limit},
    )
    if not rows and instrument:
        _ensure_instrument(db, instrument)
    return rows


InstrumentQ = Annotated[
    str, Query(min_length=1, max_length=20, description="Enstrüman kodu, ör. THYAO, USDTRY, XAUTRY_GRAM")
]
Start = Annotated[date | None, Query(description="Başlangıç tarihi (dahil), YYYY-MM-DD")]
End = Annotated[date | None, Query(description="Bitiş tarihi (dahil), YYYY-MM-DD")]
Limit = Annotated[int, Query(ge=1, le=MAX_LIMIT, description="En fazla kaç gün (en yeniler)")]

app = FastAPI(
    title="BorsaVeriTakip API",
    version="0.1.0",
    description="BIST, döviz ve altın günlük fiyatları, teknik göstergeler ve korelasyonlar (salt-okunur).",
)


# --- Uç noktalar --------------------------------------------------------------------------------------------

@app.get("/health", response_model=Health, tags=["sistem"], summary="Sağlık kontrolü")
def health(db: DbDep) -> Health:
    db.query("SELECT 1")
    return Health(status="ok", database="ok")


@app.get("/instruments", response_model=list[Instrument], tags=["veri"], summary="İzlenen enstrümanlar")
def instruments(db: DbDep, asset_class: Annotated[Literal["fx", "stock", "index", "gold"] | None, Query()] = None):
    return db.query(
        "SELECT instrument_code, instrument_name, asset_class, currency, first_price_date, last_price_date "
        "FROM marts.dim_instrument WHERE (%(ac)s::text IS NULL OR asset_class = %(ac)s) ORDER BY instrument_code",
        {"ac": asset_class},
    )


@app.get("/prices", response_model=list[Price], tags=["veri"], summary="Günlük fiyatlar (OHLCV)")
def prices(db: DbDep, instrument: InstrumentQ, start: Start = None, end: End = None, limit: Limit = DEFAULT_LIMIT):
    return _series(
        db, "fact_daily_prices",
        "instrument_code, price_date, asset_class, currency, source, open, high, low, close, adj_close, volume, "
        "has_valid_ohlc",
        _code(instrument), start, end, limit,
    )


@app.get("/indicators", response_model=list[Indicator], tags=["veri"], summary="Teknik göstergeler")
def indicators(db: DbDep, instrument: InstrumentQ, start: Start = None, end: End = None,
               limit: Limit = DEFAULT_LIMIT):
    return _series(
        db, "mart_indicators",
        "instrument_code, price_date, asset_class, adj_close, sma_20, sma_50, sma_200, ema_12, ema_26, rsi_14, "
        "rsi_zone, volatility_20d",
        _code(instrument), start, end, limit,
    )


@app.get("/correlations", response_model=list[Correlation], tags=["veri"],
         summary="Hareketli korelasyon (60 / 252 günlük)")
def correlations(
    db: DbDep,
    window: Annotated[int, Query(description="Pencere (ortak işlem günü): 60 veya 252")] = 60,
    instrument_a: Annotated[str | None, Query(max_length=20, description="Çiftin bir tarafı")] = None,
    instrument_b: Annotated[str | None, Query(max_length=20, description="Çiftin diğer tarafı")] = None,
    start: Start = None,
    end: End = None,
    limit: Limit = DEFAULT_LIMIT,
):
    """Tarih verilmezse **son güne** ait tüm çiftler (ısı haritası için) döner.

    `instrument_a`/`instrument_b` yalnızca biri verilirse o enstrümanı içeren çiftler (iki yönde),
    ikisi de verilirse o çiftin zaman serisi gelir. Pencere dolmadan korelasyon NULL'dır ve elenir.
    """
    if window not in CORR_WINDOWS:  # sütun adı bundan türetilir: yalnızca bilinen pencereler
        raise HTTPException(status_code=422, detail=f"window {CORR_WINDOWS} değerlerinden biri olmalı")
    _check_range(start, end)
    a, b = _code(instrument_a), _code(instrument_b)
    col = f"corr_{window}d"  # window beyaz listeyle doğrulandı
    where = [f"{col} IS NOT NULL"]
    params: dict = {"limit": limit}
    if a and b:
        a, b = sorted((a, b))  # tabloda her çift bir kez, a < b
        where += ["instrument_a = %(a)s", "instrument_b = %(b)s"]
        params |= {"a": a, "b": b}
    elif a or b:
        where.append("(instrument_a = %(x)s OR instrument_b = %(x)s)")
        params["x"] = a or b
    if start or end:
        if start:
            where.append("price_date >= %(start)s")
            params["start"] = start
        if end:
            where.append("price_date <= %(end)s")
            params["end"] = end
    else:
        where.append(f"price_date = (SELECT max(price_date) FROM marts.mart_correlations WHERE {col} IS NOT NULL)")
    rows = db.query(
        "SELECT * FROM (SELECT instrument_a, instrument_b, asset_class_a, asset_class_b, price_date, "
        f"{window} AS window, {col} AS correlation FROM marts.mart_correlations WHERE {' AND '.join(where)} "
        "ORDER BY price_date DESC, instrument_a, instrument_b LIMIT %(limit)s) AS t "
        "ORDER BY price_date, instrument_a, instrument_b",
        params,
    )
    if not rows:
        for code in (a, b):
            if code:
                _ensure_instrument(db, code)
    return rows
