"""Streamlit arayüzü: API istemcisi, tarih aralıkları, özet metrikler ve grafikler (ağ/DB gerektirmez)."""
from datetime import date
from pathlib import Path

import pandas as pd
import pytest
import requests

from bvt.dashboard import charts
from bvt.dashboard.client import ApiClient, ApiError, api_url, to_frame

# --- API istemcisi ------------------------------------------------------------------------------------------


class FakeResponse:
    def __init__(self, status=200, payload=None):
        self.status_code, self.payload = status, payload

    def json(self):
        if self.payload is None:
            raise ValueError("json yok")
        return self.payload


class FakeSession:
    def __init__(self, *responses):
        self.responses, self.calls = list(responses), []

    def get(self, url, params=None, timeout=None):
        self.calls.append((url, params, timeout))
        r = self.responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


def make_client(*responses):
    session = FakeSession(*responses)
    return ApiClient("http://api:8000/", session=session, sleep=lambda s: None), session


PRICE_ROWS = [
    {"instrument_code": "THYAO", "price_date": "2024-01-03", "asset_class": "stock", "currency": "TRY",
     "source": "yfinance", "open": 10, "high": 12, "low": 9, "close": 11, "adj_close": 11, "volume": 100,
     "has_valid_ohlc": True},
    {"instrument_code": "THYAO", "price_date": "2024-01-02", "asset_class": "stock", "currency": "TRY",
     "source": "yfinance", "open": 9, "high": 10.5, "low": 8.5, "close": 10, "adj_close": 10, "volume": 50,
     "has_valid_ohlc": True},
]


def test_api_url_from_env(monkeypatch):
    monkeypatch.setenv("BVT_API_URL", "http://api:8000/")
    assert api_url() == "http://api:8000"
    monkeypatch.delenv("BVT_API_URL")
    assert api_url() == "http://localhost:8000"


def test_prices_params_and_frame():
    client, session = make_client(FakeResponse(200, PRICE_ROWS))
    df = client.prices("THYAO", start=date(2024, 1, 1))
    url, params, timeout = session.calls[0]
    assert url == "http://api:8000/prices"
    assert params == {"instrument": "THYAO", "start": "2024-01-01", "limit": 5000}  # None parametreler gitmez
    assert timeout == 10.0
    assert list(df["price_date"]) == [pd.Timestamp("2024-01-02"), pd.Timestamp("2024-01-03")]  # artan sıra
    assert df["close"].dtype == float


def test_empty_prices_have_columns():
    client, _ = make_client(FakeResponse(200, []))
    df = client.prices("THYAO")
    assert df.empty and "adj_close" in df.columns


def test_instruments_dates_parsed():
    rows = [{"instrument_code": "USDTRY", "instrument_name": "Dolar", "asset_class": "fx", "currency": "TRY",
             "first_price_date": "2020-01-01", "last_price_date": "2024-01-05"}]
    client, session = make_client(FakeResponse(200, rows))
    df = client.instruments("fx")
    assert session.calls[0][1] == {"asset_class": "fx"}
    assert df.loc[0, "last_price_date"] == date(2024, 1, 5)


def test_4xx_is_not_retried_and_detail_shown():
    client, session = make_client(FakeResponse(404, {"detail": "Bilinmeyen enstrüman: YOK"}))
    with pytest.raises(ApiError, match="Bilinmeyen enstrüman") as exc:
        client.prices("YOK")
    assert exc.value.status == 404
    assert len(session.calls) == 1


def test_validation_error_detail_list():
    client, _ = make_client(FakeResponse(422, {"detail": [{"msg": "start, end'den büyük olamaz"}]}))
    with pytest.raises(ApiError, match="büyük olamaz"):
        client.prices("THYAO")


def test_5xx_retried_then_succeeds():
    client, session = make_client(FakeResponse(502, None), FakeResponse(200, PRICE_ROWS))
    assert len(client.prices("THYAO")) == 2
    assert len(session.calls) == 2


def test_503_after_retries_is_friendly():
    client, session = make_client(*[FakeResponse(503, {"detail": "x"})] * 3)
    with pytest.raises(ApiError, match="Veritabanına ulaşılamıyor"):
        client.prices("THYAO")
    assert len(session.calls) == 3


def test_connection_error_after_retries():
    client, session = make_client(*[requests.ConnectionError("yok")] * 3)
    with pytest.raises(ApiError, match="ulaşılamıyor: http://api:8000"):
        client.instruments()
    assert len(session.calls) == 3


def test_health_false_on_error():
    client, _ = make_client(*[requests.Timeout()] * 3)
    assert client.health() is False
    client, _ = make_client(FakeResponse(200, {"status": "ok", "database": "ok"}))
    assert client.health() is True


# --- Tarih aralığı ve özet ----------------------------------------------------------------------------------


@pytest.mark.parametrize(("preset", "expected_start"), [
    ("1A", date(2024, 5, 15)), ("1Y", date(2023, 6, 16)), ("YB", date(2024, 1, 1)), ("Tümü", None),
])
def test_resolve_range(preset, expected_start):
    assert charts.resolve_range(preset, date(2024, 6, 15)) == (expected_start, date(2024, 6, 15))


def test_resolve_range_unknown():
    with pytest.raises(ValueError):
        charts.resolve_range("2G", date(2024, 1, 1))


def frame(rows):
    return to_frame(rows, ["instrument_code", "price_date", "open", "high", "low", "close", "adj_close", "volume"])


def test_summarize():
    df = frame([
        {"price_date": "2024-01-02", "open": 9, "high": 10.5, "low": 8.5, "close": 10, "adj_close": 10},
        {"price_date": "2024-01-03", "open": 10, "high": 12, "low": 9, "close": 11, "adj_close": 11},
        {"price_date": "2024-01-04", "open": 11, "high": 13, "low": 10, "close": 12.1, "adj_close": 12.1},
    ])
    s = charts.summarize(df)
    assert s.last == 12.1 and s.last_date == date(2024, 1, 4)
    assert s.day_change == pytest.approx(0.1)
    assert s.period_return == pytest.approx(0.21)
    assert (s.high, s.low, s.days) == (13, 8.5, 3)


def test_summarize_close_only_and_empty():
    df = frame([{"price_date": "2024-01-02", "close": 5.0}])
    s = charts.summarize(df)
    assert (s.last, s.day_change, s.period_return, s.high, s.low) == (5.0, None, None, 5.0, 5.0)
    assert charts.summarize(frame([])) is None
    assert charts.value_column(df) == "close"
    assert not charts.has_ohlc(df)


def test_normalize_uses_common_start():
    usd = frame([{"price_date": d, "adj_close": v} for d, v in
                 [("2024-01-01", 30), ("2024-01-02", 31), ("2024-01-03", 33)]])
    bist = frame([{"price_date": d, "adj_close": v} for d, v in [("2024-01-02", 200), ("2024-01-03", 210)]])
    norm = charts.normalize({"USDTRY": usd, "XU100": bist, "BOS": frame([])})
    assert set(norm["instrument_code"]) == {"USDTRY", "XU100"}
    assert norm["price_date"].min() == pd.Timestamp("2024-01-02")  # ortak ilk gün
    first = norm[norm["price_date"] == pd.Timestamp("2024-01-02")]
    assert list(first["value"]) == [100.0, 100.0]
    last = norm[norm["price_date"] == pd.Timestamp("2024-01-03")].set_index("instrument_code")["value"]
    assert last["USDTRY"] == pytest.approx(33 / 31 * 100)
    assert last["XU100"] == pytest.approx(105.0)
    assert charts.normalize({}).empty


# --- Grafikler ----------------------------------------------------------------------------------------------


def test_candlestick_with_volume_drops_incomplete_rows():
    df = to_frame(PRICE_ROWS + [{"price_date": "2024-01-04", "close": 12, "volume": 0}],
                  ["price_date", "open", "high", "low", "close", "adj_close", "volume"])
    fig = charts.candlestick_figure(df, "THYAO", "TRY")
    types = [t.type for t in fig.data]
    assert types == ["candlestick", "bar"]
    assert len(fig.data[0].x) == 2  # OHLC'si eksik satır mumdan çıktı
    assert fig.layout.xaxis.rangeslider.visible is False


def test_line_without_volume_single_panel():
    df = frame([{"price_date": "2024-01-02", "close": 30.0}, {"price_date": "2024-01-03", "close": 31.0}])
    fig = charts.line_figure(df, "USDTRY", "TRY")
    assert [t.type for t in fig.data] == ["scatter"]
    assert fig.data[0].name == "Kapanış"
    assert fig.layout.yaxis.title.text == "TRY"


def test_comparison_figure_one_trace_per_instrument():
    norm = pd.DataFrame({"price_date": pd.to_datetime(["2024-01-02"] * 2), "instrument_code": ["A", "B"],
                         "value": [100.0, 100.0]})
    fig = charts.comparison_figure(norm)
    assert [t.name for t in fig.data] == ["A", "B"]


def test_tabs_cover_all_asset_classes():
    covered = {c for classes in charts.TABS.values() for c in classes}
    assert covered == {"fx", "gold", "stock", "index"}  # bvt.api /instruments asset_class değerleri


# --- Streamlit sayfası (sahte API ile uçtan uca çizim) ------------------------------------------------------


APP = Path(__file__).resolve().parents[1] / "src" / "bvt" / "dashboard" / "app.py"


def test_app_renders_with_fake_api(monkeypatch):
    testing = pytest.importorskip("streamlit.testing.v1")
    instruments = pd.DataFrame([
        {"instrument_code": "USDTRY", "instrument_name": "Dolar", "asset_class": "fx", "currency": "TRY",
         "first_price_date": date(2024, 1, 2), "last_price_date": date(2024, 1, 3)},
        {"instrument_code": "THYAO", "instrument_name": "THY", "asset_class": "stock", "currency": "TRY",
         "first_price_date": date(2024, 1, 2), "last_price_date": date(2024, 1, 3)},
    ])
    prices = to_frame(PRICE_ROWS, list(PRICE_ROWS[0]))
    monkeypatch.setattr(ApiClient, "instruments", lambda self, asset_class=None: instruments)
    monkeypatch.setattr(ApiClient, "prices", lambda self, code, start=None, end=None, limit=5000: prices)
    monkeypatch.setattr(ApiClient, "health", lambda self: True)
    # Gün 19 sekmeleri/katmanları: veri yokken de sayfa hatasız çizilmeli
    monkeypatch.setattr(ApiClient, "indicators", lambda self, code, start=None, end=None, limit=5000:
                        to_frame([], ["price_date", "rsi_14"]))
    monkeypatch.setattr(ApiClient, "correlations", lambda self, window=60: pd.DataFrame(
        columns=["instrument_a", "instrument_b", "asset_class_a", "asset_class_b", "price_date", "correlation"]))
    monkeypatch.setattr(ApiClient, "intraday_latest", lambda self, source=None: pd.DataFrame(
        columns=["symbol", "source", "ts", "kind", "price", "currency", "ma_5m", "ma_15m", "n_15m"]))
    monkeypatch.setattr(ApiClient, "pipeline_health", lambda self: {
                        "status": "ok", "checked_at": "2024-01-03T10:00:00Z",
                        "problems": [], "last_runs": [], "recent_alerts": [], "stream": {}})

    at = testing.AppTest.from_file(str(APP), default_timeout=30).run()
    assert not at.exception
    assert [t.label for t in at.tabs][:len(charts.TABS)] == list(charts.TABS)
    assert at.selectbox[0].value == "USDTRY"
    assert len(at.metric) >= 5


def test_compose_ui_service_uses_api():
    yaml = pytest.importorskip("yaml")
    root = APP.parents[3]
    services = yaml.safe_load((root / "docker-compose.yml").read_text(encoding="utf-8"))["services"]
    ui = services["ui"]
    assert ui["profiles"] == ["ui"] and "ui" in services["api"]["profiles"]  # `--profile ui` API'yi de kaldırır
    assert ui["environment"]["BVT_API_URL"] == "http://api:8000"
    assert ui["depends_on"]["api"]["condition"] == "service_healthy"
    assert (root / ui["build"]["dockerfile"]).is_file()
