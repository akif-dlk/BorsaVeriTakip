"""FastAPI uç noktaları: sahte Db ile (PostgreSQL gerekmez)."""
from datetime import date

import psycopg
import pytest
from fastapi.testclient import TestClient

from bvt import api


class FakeDb:
    def __init__(self, rows=None, known=("THYAO", "USDTRY")):
        self.rows, self.known, self.calls = rows or [], set(known), []

    def query(self, sql, params=()):
        self.calls.append((sql, params))
        if "FROM marts.dim_instrument WHERE instrument_code" in sql:
            return [{"?column?": 1}] if params[0] in self.known else []
        return self.rows


@pytest.fixture
def client():
    def make(db):
        api.app.dependency_overrides[api.get_db] = lambda: db
        return TestClient(api.app)

    yield make
    api.app.dependency_overrides.clear()


PRICE = {"instrument_code": "THYAO", "price_date": date(2024, 1, 2), "asset_class": "stock", "currency": "TRY",
         "source": "yfinance", "open": 1.0, "high": 2.0, "low": 0.5, "close": 1.5, "adj_close": 1.5,
         "volume": 100, "has_valid_ohlc": True}


def test_health(client):
    r = client(FakeDb()).get("/health")
    assert r.status_code == 200
    assert r.json() == {"status": "ok", "database": "ok"}


def test_prices_ok_and_params(client):
    db = FakeDb([PRICE])
    r = client(db).get("/prices", params={"instrument": " thyao ", "start": "2024-01-01", "limit": 10})
    assert r.status_code == 200
    assert r.json()[0]["close"] == 1.5
    assert r.json()[0]["price_date"] == "2024-01-02"
    sql, params = db.calls[0]
    assert params == {"code": "THYAO", "start": date(2024, 1, 1), "end": None, "limit": 10}
    assert "THYAO" not in sql  # değerler SQL'e gömülmez


def test_prices_unknown_instrument_404(client):
    assert client(FakeDb([])).get("/prices", params={"instrument": "YOK"}).status_code == 404


def test_prices_known_but_empty_range_is_empty_list(client):
    r = client(FakeDb([])).get("/prices", params={"instrument": "THYAO", "start": "2000-01-01", "end": "2000-01-02"})
    assert r.status_code == 200
    assert r.json() == []


@pytest.mark.parametrize("params", [
    {}, {"instrument": "THYAO", "limit": 0}, {"instrument": "THYAO", "limit": api.MAX_LIMIT + 1},
    {"instrument": "THYAO", "start": "2024-02-01", "end": "2024-01-01"}, {"instrument": "THYAO", "start": "bozuk"},
])
def test_prices_validation(client, params):
    assert client(FakeDb([PRICE])).get("/prices", params=params).status_code == 422


def test_injection_attempt_stays_a_parameter(client):
    db = FakeDb([PRICE])
    client(db).get("/prices", params={"instrument": "x'; DROP TABLE a;--"})
    sql, params = db.calls[0]
    assert "DROP" not in sql
    assert "DROP" in params["code"]


def test_indicators(client):
    row = {"instrument_code": "THYAO", "price_date": date(2024, 1, 2), "asset_class": "stock", "adj_close": 1.5,
           "sma_20": None, "rsi_14": 55.0, "rsi_zone": "neutral"}
    r = client(FakeDb([row])).get("/indicators", params={"instrument": "THYAO"})
    assert r.status_code == 200
    assert r.json()[0]["rsi_14"] == 55.0
    assert r.json()[0]["sma_20"] is None


def test_correlations_default_latest_day_and_window(client):
    db = FakeDb([{"instrument_a": "THYAO", "instrument_b": "USDTRY", "asset_class_a": "stock",
                  "asset_class_b": "fx", "price_date": date(2024, 1, 2), "window": 60, "correlation": -0.4}])
    r = client(db).get("/correlations")
    assert r.status_code == 200
    assert r.json()[0]["correlation"] == -0.4
    sql = db.calls[0][0]
    assert "corr_60d" in sql
    assert "max(price_date)" in sql


def test_correlations_pair_is_sorted_and_window_252(client):
    db = FakeDb([])
    client(db).get("/correlations", params={"window": 252, "instrument_a": "usdtry", "instrument_b": "thyao",
                                            "start": "2024-01-01"})
    sql, params = db.calls[0]
    assert "corr_252d" in sql
    assert "max(price_date)" not in sql
    assert (params["a"], params["b"]) == ("THYAO", "USDTRY")


def test_correlations_rejects_bad_window(client):
    assert client(FakeDb()).get("/correlations", params={"window": 30}).status_code == 422


def test_correlations_unknown_instrument_404(client):
    assert client(FakeDb([])).get("/correlations", params={"instrument_a": "YOK"}).status_code == 404


def test_instruments_filter(client):
    db = FakeDb([{"instrument_code": "THYAO", "asset_class": "stock", "currency": "TRY"}])
    c = client(db)
    assert c.get("/instruments", params={"asset_class": "stock"}).json()[0]["instrument_code"] == "THYAO"
    assert c.get("/instruments", params={"asset_class": "crypto"}).status_code == 422


def test_db_unreachable_gives_503(monkeypatch):
    def boom(attempts=3):
        raise psycopg.OperationalError("down")

    monkeypatch.setattr(api, "connect", boom)
    assert TestClient(api.app).get("/health").status_code == 503


def test_openapi_lists_endpoints():
    paths = TestClient(api.app).get("/openapi.json").json()["paths"]
    assert {"/prices", "/indicators", "/correlations", "/instruments", "/health", "/intraday", "/intraday/latest",
            "/pipeline/health"} <= set(paths)
