"""Gün 19 API uç noktaları: canlı akış (/intraday*) ve pipeline sağlığı (/pipeline/health), sahte Db ile."""
from datetime import UTC, date, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from bvt import api
from bvt.alerts import Problem


class FakeConn:
    def __init__(self):
        self.rollbacks = 0

    def rollback(self):
        self.rollbacks += 1


class RoutingDb:
    """SQL'deki tablo adına göre satır döner; `None` = tablo yok (query_optional → None)."""

    def __init__(self, routes):
        self.routes, self.calls, self.conn = routes, [], FakeConn()

    def query(self, sql, params=()):
        rows = self.query_optional(sql, params)
        return rows or []

    def query_optional(self, sql, params=()):
        self.calls.append((sql, params))
        for needle, rows in self.routes.items():
            if needle in sql:
                return rows
        return []


@pytest.fixture
def client():
    def make(db):
        api.app.dependency_overrides[api.get_db] = lambda: db
        return TestClient(api.app)

    yield make
    api.app.dependency_overrides.clear()


NOW = datetime.now(UTC)
POINT = {"symbol": "USDTRY", "source": "simulated", "ts": NOW, "kind": "fx", "price": 34.5, "currency": "TRY",
         "ma_5m": 34.4, "ma_15m": 34.3, "n_15m": 15}


def test_intraday_latest(client):
    db = RoutingDb({"latest_intraday": [POINT]})
    r = client(db).get("/intraday/latest", params={"source": " Simulated "})
    assert r.status_code == 200
    assert r.json()[0]["symbol"] == "USDTRY" and r.json()[0]["n_15m"] == 15
    assert db.calls[0][1] == {"src": "simulated"}


def test_intraday_latest_without_stream_schema_is_empty(client):
    assert client(RoutingDb({"latest_intraday": None})).get("/intraday/latest").json() == []


def test_intraday_series_params(client):
    db = RoutingDb({"intraday_moving_avg": [POINT]})
    r = client(db).get("/intraday", params={"symbol": "usdtry", "minutes": 30})
    assert r.status_code == 200
    sql, params = db.calls[0]
    assert params == {"sym": "USDTRY", "src": None, "min": 30}
    assert "USDTRY" not in sql and "make_interval" in sql  # pencere son fiyata göre, değerler parametre


@pytest.mark.parametrize("params", [{}, {"symbol": "USDTRY", "minutes": 0},
                                    {"symbol": "USDTRY", "minutes": api.INTRADAY_MAX_MINUTES + 1}])
def test_intraday_validation(client, params):
    assert client(RoutingDb({})).get("/intraday", params=params).status_code == 422


def _health_db(runs=(), alerts=(), stream=None):
    return RoutingDb({
        "ops.pipeline_runs": list(runs),
        "ops.alerts": list(alerts),
        "streaming.intraday_prices": [stream] if stream is not None else None,
    })


def test_pipeline_health_ok(client, monkeypatch):
    monkeypatch.setattr(api, "collect_problems", lambda conn, ref, now: [])
    started = NOW - timedelta(hours=3)
    runs = [{"source": "fx", "status": "success", "run_trigger": "airflow", "started_at": started,
             "finished_at": started + timedelta(seconds=12), "rows_loaded": 4, "error": None}]
    alerts = [{"sent_at": NOW - timedelta(days=1), "kind": "health_check", "severity": "warn", "title": "x",
               "channels": ["telegram"]}]
    db = _health_db(runs, alerts, {"last_ts": NOW - timedelta(seconds=90), "symbols": 3})
    body = client(db).get("/pipeline/health").json()
    assert body["status"] == "ok"
    assert body["problems"] == []
    assert body["last_runs"][0]["source"] == "fx"
    assert body["recent_alerts"][0]["channels"] == ["telegram"]
    assert body["stream"]["symbols"] == 3
    assert 80 <= body["stream"]["lag_seconds"] <= 200
    assert body["reference_date"] == date.today().isoformat()


def test_pipeline_health_failed_run_and_warnings(client, monkeypatch):
    monkeypatch.setattr(api, "collect_problems",
                        lambda conn, ref, now: [Problem("warn", "missing_days", "stocks/THYAO", "2 gün eksik")])
    runs = [{"source": "stocks", "status": "failed", "run_trigger": "airflow", "started_at": NOW,
             "finished_at": NOW, "rows_loaded": 0, "error": "x" * 1000}]
    body = client(_health_db(runs)).get("/pipeline/health").json()
    assert body["status"] == "error"
    assert [p["kind"] for p in body["problems"]] == ["task_failed", "missing_days"]  # hatalar önce
    assert len(body["last_runs"][0]["error"]) == api.ERROR_TEXT_MAX
    assert body["stream"] == {"last_ts": None, "symbols": 0, "lag_seconds": None}  # akış şeması yok


def test_pipeline_health_warn_only(client, monkeypatch):
    monkeypatch.setattr(api, "collect_problems",
                        lambda conn, ref, now: [Problem("warn", "price_anomaly", "THYAO/jump", "1 gün")])
    assert client(_health_db()).get("/pipeline/health").json()["status"] == "warn"


def test_pipeline_health_survives_check_crash(client, monkeypatch):
    def boom(conn, ref, now):
        raise RuntimeError("bozuk sorgu")

    monkeypatch.setattr(api, "collect_problems", boom)
    db = _health_db()
    body = client(db).get("/pipeline/health").json()
    assert body["status"] == "error"
    assert body["problems"][0]["kind"] == "health_check"
    assert "bozuk sorgu" not in body["problems"][0]["detail"]  # iç ayrıntı sızmaz
    assert db.conn.rollbacks == 1


def test_query_optional_rolls_back_on_missing_table():
    import psycopg

    class Cur:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def execute(self, sql, params):
            raise psycopg.errors.UndefinedTable("yok")

    class Conn(FakeConn):
        def cursor(self, row_factory=None):
            return Cur()

    conn = Conn()
    assert api.Db(conn).query_optional("SELECT 1 FROM streaming.latest_intraday") is None
    assert conn.rollbacks == 1


def test_run_problems_only_failed():
    runs = [{"source": "fx", "status": "success", "started_at": NOW, "error": None},
            {"source": "gold", "status": "failed", "started_at": NOW, "error": "timeout"}]
    (p,) = api.run_problems(runs)
    assert (p.severity, p.kind, p.subject) == ("error", "task_failed", "pipeline/gold")
    assert "timeout" in p.detail
