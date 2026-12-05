"""Salt-okunur REST API (FastAPI): dbt mart tablolarını (`marts.*`) JSON olarak sunar.

Uç noktalar (Swagger: /docs, ReDoc: /redoc, şema: /openapi.json):
    GET /health                      veritabanı erişimi
    GET /instruments                 izlenen enstrümanlar (dim_instrument)
    GET /prices?instrument=THYAO     günlük OHLCV   (marts.fact_daily_prices)
    GET /indicators?instrument=...   SMA/EMA/RSI/volatilite (marts.mart_indicators)
    GET /correlations?window=60      hareketli korelasyon (marts.mart_correlations)
    GET /intraday/latest             canlı akış: sembol başına son dakikalık fiyat (streaming.latest_intraday)
    GET /intraday?symbol=USDTRY      canlı akış: son N dakika + 5/15 dk hareketli ortalama
    GET /pipeline/health             pipeline sağlık durumu: bayat veri, dbt testleri, son çalışmalar, alarmlar

Tüm sorgular parametrelidir (SQL enjeksiyonu yok), her istek salt-okunur oturumda çalışır. Zaman serisi
uç noktaları varsayılan olarak en son `limit` günü döner ve tarihe göre artan sırada verir (grafiklere hazır).
Çalıştırma: `uvicorn bvt.api:app --host 0.0.0.0 --port 8000`.
"""
from __future__ import annotations

import logging
from collections.abc import Iterator
from datetime import UTC, date, datetime
from typing import Annotated, Literal

import psycopg
from fastapi import Depends, FastAPI, HTTPException, Query
from psycopg.rows import dict_row
from pydantic import BaseModel

from bvt.alerts import Problem, collect_problems
from bvt.db import connect

log = logging.getLogger("bvt.api")

DEFAULT_LIMIT = 500
MAX_LIMIT = 5000
CORR_WINDOWS = (60, 252)
INTRADAY_DEFAULT_MINUTES = 120
INTRADAY_MAX_MINUTES = 24 * 60
RECENT_ALERTS = 10
ERROR_TEXT_MAX = 300


# --- Veritabanı erişimi (testlerde `get_db` bağımlılığı değiştirilir) ---------------------------------------

class Db:
    """İnce sarmalayıcı: parametreli sorguyu sözlük satırlarına çevirir."""

    def __init__(self, conn: psycopg.Connection):
        self.conn = conn

    def query(self, sql: str, params: tuple | dict = ()) -> list[dict]:
        with self.conn.cursor(row_factory=dict_row) as cur:
            cur.execute(sql, params)
            return cur.fetchall()

    def query_optional(self, sql: str, params: tuple | dict = ()) -> list[dict] | None:
        """Tablo/görünüm henüz yoksa (ör. akış veya ops şeması kurulmadı) None; işlem geri alınır."""
        try:
            return self.query(sql, params)
        except psycopg.errors.UndefinedTable:
            self.conn.rollback()
            return None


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


class IntradayPoint(BaseModel):
    symbol: str
    source: str
    ts: datetime
    kind: str
    price: float
    currency: str
    ma_5m: float | None = None
    ma_15m: float | None = None
    n_15m: int | None = None


class HealthProblem(BaseModel):
    severity: Literal["error", "warn"]
    kind: str
    subject: str
    detail: str


class PipelineRun(BaseModel):
    source: str
    status: str
    run_trigger: str | None = None
    started_at: datetime
    finished_at: datetime | None = None
    rows_loaded: int | None = None
    error: str | None = None


class AlertRecord(BaseModel):
    sent_at: datetime
    kind: str
    severity: str
    title: str
    channels: list[str] = []


class StreamStatus(BaseModel):
    last_ts: datetime | None = None
    symbols: int = 0
    lag_seconds: float | None = None   # son akış fiyatının yaşı (kontrol anına göre)


class PipelineHealth(BaseModel):
    status: Literal["ok", "warn", "error"]
    checked_at: datetime
    reference_date: date
    problems: list[HealthProblem]
    last_runs: list[PipelineRun]
    recent_alerts: list[AlertRecord]
    stream: StreamStatus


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


# --- Canlı akış (Gün 19) ------------------------------------------------------------------------------------

Source = Annotated[str | None, Query(max_length=20, description="Akış kaynağı: yfinance veya simulated")]
INTRADAY_COLUMNS = "symbol, source, ts, kind, price, currency, ma_5m, ma_15m, n_15m"


def _source(value: str | None) -> str | None:
    return value.strip().lower() if value and value.strip() else None


@app.get("/intraday/latest", response_model=list[IntradayPoint], tags=["akış"],
         summary="Sembol başına son dakikalık fiyat ve 5/15 dk ortalamalar")
def intraday_latest(db: DbDep, source: Source = None):
    """Akış (`streaming` profili) hiç çalışmadıysa boş liste döner."""
    rows = db.query_optional(
        f"SELECT {INTRADAY_COLUMNS} FROM streaming.latest_intraday "
        "WHERE (%(src)s::text IS NULL OR source = %(src)s) ORDER BY symbol, source",
        {"src": _source(source)},
    )
    return rows or []


@app.get("/intraday", response_model=list[IntradayPoint], tags=["akış"],
         summary="Bir sembolün son N dakikalık akışı (5/15 dk hareketli ortalama ile)")
def intraday(
    db: DbDep,
    symbol: Annotated[str, Query(min_length=1, max_length=20, description="ör. USDTRY, THYAO")],
    minutes: Annotated[int, Query(ge=1, le=INTRADAY_MAX_MINUTES, description="Pencere (dakika)")] = (
        INTRADAY_DEFAULT_MINUTES),
    source: Source = None,
):
    """Pencere, sembolün **son** fiyatına göre hesaplanır: piyasa kapandıktan sonra da son seans görünür."""
    rows = db.query_optional(
        f"SELECT {INTRADAY_COLUMNS} FROM streaming.intraday_moving_avg "
        "WHERE symbol = %(sym)s AND (%(src)s::text IS NULL OR source = %(src)s) "
        "AND ts >= (SELECT max(p.ts) FROM streaming.intraday_prices p WHERE p.symbol = %(sym)s "
        "AND (%(src)s::text IS NULL OR p.source = %(src)s)) - make_interval(mins => %(min)s) "
        "ORDER BY ts, source",
        {"sym": _code(symbol), "src": _source(source), "min": minutes},
    )
    return rows or []


# --- Pipeline sağlığı (Gün 19) ------------------------------------------------------------------------------

LAST_RUNS_SQL = """
SELECT DISTINCT ON (source) source, status, run_trigger, started_at, finished_at, rows_loaded, error
  FROM ops.pipeline_runs ORDER BY source, started_at DESC
"""
RECENT_ALERTS_SQL = "SELECT sent_at, kind, severity, title, channels FROM ops.alerts ORDER BY sent_at DESC LIMIT %(n)s"
STREAM_STATUS_SQL = "SELECT max(ts) AS last_ts, count(DISTINCT symbol) AS symbols FROM streaming.intraday_prices"


def overall_status(problems: list[Problem]) -> str:
    if any(p.severity == "error" for p in problems):
        return "error"
    return "warn" if problems else "ok"


def run_problems(runs: list[dict]) -> list[Problem]:
    """Kaynak başına son çalışma başarısızsa sorun (alarm modülündeki `task_failed` türüyle aynı)."""
    out = []
    for r in runs:
        if r["status"] == "failed":
            when = r["started_at"].strftime("%Y-%m-%d %H:%M") if r.get("started_at") else "?"
            detail = f"son çalışma başarısız ({when})"
            if r.get("error"):
                detail += f": {r['error'][:200]}"
            out.append(Problem("error", "task_failed", f"pipeline/{r['source']}", detail))
    return out


@app.get("/pipeline/health", response_model=PipelineHealth, tags=["sistem"],
         summary="Pipeline sağlık durumu (bayat veri, dbt testleri, son çalışmalar, alarmlar, akış)")
def pipeline_health(db: DbDep) -> PipelineHealth:
    """Günlük alarm görevinin (`bvt.alerts`) yaptığı kontrollerin anlık hâli; bildirim göndermez.

    `status`: herhangi bir hata → `error`, yalnızca uyarı → `warn`, sorun yok → `ok`.
    """
    now = datetime.now(UTC)
    ref = date.today()
    try:
        problems = collect_problems(db.conn, ref, now)
    except Exception as exc:  # noqa: BLE001 - kontrolün bir parçası bozulsa da panel cevap vermeli
        db.conn.rollback()
        log.exception("Sağlık kontrolü çalıştırılamadı")
        problems = [Problem("error", "health_check", "api", f"kontrol çalıştırılamadı: {type(exc).__name__}")]

    runs = db.query_optional(LAST_RUNS_SQL) or []
    for r in runs:
        if r.get("error"):
            r["error"] = r["error"][:ERROR_TEXT_MAX]
    problems = sorted(problems + run_problems(runs), key=lambda p: (p.severity != "error", p.kind, p.subject))

    alerts = db.query_optional(RECENT_ALERTS_SQL, {"n": RECENT_ALERTS}) or []
    stream_row = (db.query_optional(STREAM_STATUS_SQL) or [{}])[0]
    last_ts = stream_row.get("last_ts")
    stream = StreamStatus(last_ts=last_ts, symbols=int(stream_row.get("symbols") or 0),
                          lag_seconds=(now - last_ts).total_seconds() if last_ts else None)
    return PipelineHealth(
        status=overall_status(problems), checked_at=now, reference_date=ref,
        problems=[HealthProblem(severity=p.severity, kind=p.kind, subject=p.subject, detail=p.detail)
                  for p in problems],
        last_runs=runs, recent_alerts=alerts, stream=stream,
    )
