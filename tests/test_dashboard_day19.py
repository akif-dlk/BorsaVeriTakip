"""Gün 19 arayüzü: gösterge katmanları, RSI paneli, korelasyon ısı haritası, canlı akış ve sağlık paneli."""
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pandas as pd
import pytest

from bvt.dashboard import charts
from bvt.dashboard.client import INDICATOR_COLUMNS, ApiClient, to_frame
from test_dashboard import PRICE_ROWS, FakeResponse, make_client

# --- İstemci ------------------------------------------------------------------------------------------------


def test_indicators_and_correlations_clients():
    ind = [{"instrument_code": "THYAO", "price_date": "2024-01-02", "asset_class": "stock", "adj_close": 10,
            "sma_20": 9.5, "rsi_14": "55.5", "rsi_zone": "neutral"}]
    client, session = make_client(FakeResponse(200, ind))
    df = client.indicators("THYAO", start=date(2024, 1, 1))
    assert session.calls[0][0].endswith("/indicators")
    assert df["rsi_14"].iloc[0] == 55.5 and pd.isna(df["sma_200"].iloc[0])

    corr = [{"instrument_a": "A", "instrument_b": "B", "asset_class_a": "fx", "asset_class_b": "stock",
             "price_date": "2024-01-02", "window": 252, "correlation": 0.3}]
    client, session = make_client(FakeResponse(200, corr))
    df = client.correlations(252)
    assert session.calls[0][1] == {"window": 252, "limit": 5000}
    assert df["correlation"].dtype == float


def test_intraday_clients_parse_utc():
    rows = [{"symbol": "USDTRY", "source": "simulated", "ts": "2024-01-02T10:01:00+00:00", "kind": "fx",
             "price": 30.1, "currency": "TRY", "ma_5m": 30.0, "ma_15m": None, "n_15m": 1}]
    client, session = make_client(FakeResponse(200, rows), FakeResponse(200, rows), FakeResponse(200, {"status": "ok"}))
    latest = client.intraday_latest()
    assert str(latest["ts"].dt.tz) == "UTC" and pd.isna(latest["ma_15m"].iloc[0])
    client.intraday("USDTRY", minutes=30)
    assert session.calls[1][1] == {"symbol": "USDTRY", "minutes": 30}
    assert client.pipeline_health() == {"status": "ok"}


# --- Gösterge katmanları ------------------------------------------------------------------------------------


def prices(adj_factor=1.0):
    rows = [{"price_date": f"2024-01-0{d}", "open": 10, "high": 12, "low": 9, "close": 10 + d,
             "adj_close": (10 + d) * adj_factor, "volume": 100} for d in (2, 3, 4)]
    return to_frame(rows, ["price_date", "open", "high", "low", "close", "adj_close", "volume"])


def indicators(**cols):
    base = {"price_date": ["2024-01-02", "2024-01-03", "2024-01-04"]}
    return to_frame([dict(zip(base | cols, vals, strict=True)) for vals in zip(*(base | cols).values(), strict=True)],
                    INDICATOR_COLUMNS)


def test_panel_rows():
    assert charts.panel_rows(False) == {"price": 1}
    assert charts.panel_rows(True, True) == {"price": 1, "volume": 2, "rsi": 3}
    assert charts.panel_rows(False, True) == {"price": 1, "rsi": 2}


def test_align_indicators_rescales_for_candles():
    ind = indicators(sma_20=[5.0, 6.0, 7.0], rsi_14=[40.0, 50.0, 60.0])
    out = charts.align_indicators(prices(adj_factor=0.5), ind, unadjusted=True)
    assert list(out["sma_20"]) == [10.0, 12.0, 14.0]   # close/adj_close = 2
    assert list(out["rsi_14"]) == [40.0, 50.0, 60.0]   # RSI ölçeklenmez
    same = charts.align_indicators(prices(adj_factor=0.5), ind, unadjusted=False)
    assert list(same["sma_20"]) == [5.0, 6.0, 7.0]


def test_align_indicators_missing_adj_and_empty():
    p = prices()
    p["adj_close"] = float("nan")  # ör. döviz: oran 1 kabul edilir
    out = charts.align_indicators(p, indicators(sma_20=[1.0, 2.0, 3.0]), unadjusted=True)
    assert list(out["sma_20"]) == [1.0, 2.0, 3.0]
    assert charts.align_indicators(p, None, unadjusted=True)["sma_20"].isna().all()


def test_candlestick_with_overlays_and_rsi_panel():
    ind = indicators(sma_20=[11.0, 12.0, 13.0], sma_200=[None, None, None], rsi_14=[25.0, 50.0, 75.0])
    fig = charts.candlestick_figure(prices(), "THYAO", "TRY", indicators=ind, overlays=["SMA 20", "SMA 200"],
                                    show_rsi=True)
    names = [t.name for t in fig.data]
    assert names[0] == "THYAO" and "SMA 20" in names and "RSI 14" in names
    assert "SMA 200" not in names  # yeterli geçmiş yok: boş katman çizilmez
    rsi = next(t for t in fig.data if t.name == "RSI 14")
    assert rsi.yaxis == "y3"  # fiyat, hacim, RSI
    assert list(fig.layout.yaxis3.range) == [0, 100]


def test_line_without_indicators_unchanged():
    fig = charts.line_figure(prices(), "X", "TRY", indicators=None, overlays=["SMA 20"], show_rsi=True)
    assert [t.type for t in fig.data] == ["scatter", "bar"]  # gösterge yoksa RSI paneli de açılmaz


# --- Korelasyon ---------------------------------------------------------------------------------------------

CORR = pd.DataFrame([
    {"instrument_a": "THYAO", "instrument_b": "USDTRY", "asset_class_a": "stock", "asset_class_b": "fx",
     "correlation": -0.4},
    {"instrument_a": "THYAO", "instrument_b": "XAUTRY_GRAM", "asset_class_a": "stock", "asset_class_b": "gold",
     "correlation": 0.1},
    {"instrument_a": "USDTRY", "instrument_b": "XAUTRY_GRAM", "asset_class_a": "fx", "asset_class_b": "gold",
     "correlation": 0.8},
    {"instrument_a": "AKBNK", "instrument_b": "USDTRY", "asset_class_a": "stock", "asset_class_b": "fx",
     "correlation": None},
])


def test_correlation_matrix_symmetric_and_ordered():
    m = charts.correlation_matrix(CORR)
    assert list(m.index) == ["USDTRY", "XAUTRY_GRAM", "THYAO"]  # döviz, altın, hisse; NULL çift elendi
    assert m.loc["USDTRY", "XAUTRY_GRAM"] == m.loc["XAUTRY_GRAM", "USDTRY"] == 0.8
    assert (m.values.diagonal() == 1).all()
    assert charts.correlation_matrix(CORR.iloc[3:]).empty


def test_heatmap_and_strongest_pairs():
    fig = charts.heatmap_figure(charts.correlation_matrix(CORR), "ısı")
    assert fig.data[0].type == "heatmap" and fig.data[0].zmin == -1 and fig.data[0].zmax == 1
    top = charts.strongest_pairs(CORR, 2)
    assert list(top["correlation"]) == [0.8, -0.4]


# --- Canlı akış ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize(("lag", "label"), [(None, "akış verisi yok"), (30, "canlı"), (600, "gecikmeli"),
                                            (7200, "durgun")])
def test_stream_state(lag, label):
    assert charts.stream_state(lag)[1] == label


def test_live_table_and_intraday_figure():
    now = datetime(2024, 1, 2, 10, 10, tzinfo=UTC)
    latest = pd.DataFrame({
        "symbol": ["THYAO", "USDTRY"], "source": ["simulated"] * 2, "kind": ["stock", "fx"],
        "ts": pd.to_datetime(["2024-01-02T10:05:00Z", "2024-01-02T10:09:00Z"], utc=True),
        "price": [110.0, 30.0], "currency": ["TRY"] * 2, "ma_5m": [105.0, 30.0], "ma_15m": [100.0, 0.0],
        "n_15m": [10, 10],
    })
    t = charts.live_table(latest, now)
    assert list(t["symbol"]) == ["USDTRY", "THYAO"]  # döviz önce
    assert t.loc[1, "vs_ma_15m"] == pytest.approx(0.1)
    assert pd.isna(t.loc[0, "vs_ma_15m"])  # ortalama 0: bölme yok
    assert list(t["age_min"]) == [1.0, 5.0]
    assert str(t["ts"].dt.tz) == charts.LOCAL_TZ
    assert charts.live_table(latest.iloc[0:0], now).empty

    fig = charts.intraday_figure(latest[latest["symbol"] == "THYAO"], "THYAO", "TRY")
    assert [t.name for t in fig.data] == ["Fiyat", "Ort. 5 dk", "Ort. 15 dk"]
    assert not fig.layout.xaxis.rangebreaks  # dakikalık grafikte hafta sonu kırpması yok


# --- Sağlık paneli ------------------------------------------------------------------------------------------

HEALTH = {
    "status": "error", "checked_at": "2024-01-02T10:00:00Z", "reference_date": "2024-01-02",
    "problems": [{"severity": "error", "kind": "stale_data", "subject": "fx/USDTRY", "detail": "gecikme"},
                 {"severity": "warn", "kind": "missing_days", "subject": "stocks/THYAO", "detail": "1 gün"}],
    "last_runs": [{"source": "fx", "status": "failed", "run_trigger": "airflow", "started_at": "2024-01-02T09:00:00Z",
                   "finished_at": "2024-01-02T09:00:30Z", "rows_loaded": 0, "error": "timeout"}],
    "recent_alerts": [{"sent_at": "2024-01-02T09:01:00Z", "kind": "health_check", "severity": "error",
                       "title": "alarm", "channels": []}],
    "stream": {"last_ts": None, "symbols": 0, "lag_seconds": None},
}


def test_health_frames():
    assert charts.health_badge("error") == ("🔴", "Hata var")
    assert charts.health_badge(None)[1] == "Bilinmiyor"
    p = charts.problems_frame(HEALTH)
    assert list(p[""]) == ["🔴", "🟡"]
    runs = charts.runs_frame(HEALTH)
    assert runs.loc[0, "duration_s"] == 30.0 and runs.loc[0, "status"] == "❌ failed"
    assert charts.alerts_frame(HEALTH).loc[0, "channels"] == "gönderilemedi"
    empty = {"problems": [], "last_runs": [], "recent_alerts": []}
    assert charts.problems_frame(empty).empty and charts.runs_frame(empty).empty and charts.alerts_frame(empty).empty


# --- Sayfa (sahte API ile tüm sekmeler) ---------------------------------------------------------------------

APP = Path(__file__).resolve().parents[1] / "src" / "bvt" / "dashboard" / "app.py"


def test_app_renders_all_tabs(monkeypatch):
    testing = pytest.importorskip("streamlit.testing.v1")
    inst = pd.DataFrame([{"instrument_code": "USDTRY", "instrument_name": "Dolar", "asset_class": "fx",
                          "currency": "TRY", "first_price_date": date(2024, 1, 2),
                          "last_price_date": date(2024, 1, 3)}])
    px = to_frame(PRICE_ROWS, list(PRICE_ROWS[0]))
    ind = to_frame([{"instrument_code": "USDTRY", "price_date": "2024-01-03", "adj_close": 11, "sma_20": 10.5,
                     "rsi_14": 60.0, "rsi_zone": "neutral", "volatility_20d": 0.2}], INDICATOR_COLUMNS)
    now = pd.Timestamp(datetime.now(UTC) - timedelta(seconds=30))
    live = pd.DataFrame({"symbol": ["USDTRY"], "source": ["simulated"], "ts": [now], "kind": ["fx"],
                         "price": [30.0], "currency": ["TRY"], "ma_5m": [30.0], "ma_15m": [29.9], "n_15m": [5]})
    monkeypatch.setattr(ApiClient, "instruments", lambda self, asset_class=None: inst)
    monkeypatch.setattr(ApiClient, "prices", lambda self, code, start=None, end=None, limit=5000: px)
    monkeypatch.setattr(ApiClient, "indicators", lambda self, code, start=None, end=None, limit=5000: ind)
    monkeypatch.setattr(ApiClient, "correlations", lambda self, window=60: CORR.assign(
        price_date=pd.Timestamp("2024-01-03")))
    monkeypatch.setattr(ApiClient, "intraday_latest", lambda self, source=None: live)
    monkeypatch.setattr(ApiClient, "intraday", lambda self, symbol, minutes=120, source=None: live)
    monkeypatch.setattr(ApiClient, "pipeline_health", lambda self: HEALTH)
    monkeypatch.setattr(ApiClient, "health", lambda self: True)

    at = testing.AppTest.from_file(str(APP), default_timeout=30).run()
    assert not at.exception, at.exception
    assert [t.label for t in at.tabs] == [*charts.TABS, "Korelasyon", "Canlı akış", "Sağlık"]
    assert any("RSI 14" in c.value for c in at.caption)
    assert any("Pipeline" in m.value for m in at.sidebar.markdown)
    assert any(m.label == "Genel durum" and "Hata" in m.value for m in at.metric)
