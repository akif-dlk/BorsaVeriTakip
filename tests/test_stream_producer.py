"""bvt.stream_producer birim testleri: simülatör, yfinance ayrıştırma, yayın, döngü (Kafka/yfinance taklit)."""
import json
from datetime import UTC, datetime

import numpy as np
import pandas as pd
import pytest

from bvt import stream_producer as sp
from bvt.stream_producer import Quote, SourceError


class FakeProducer:
    def __init__(self, fail_delivery=False, remaining=0):
        self.messages = []
        self.fail_delivery = fail_delivery
        self.remaining = remaining

    def produce(self, topic, value, key, on_delivery):
        self.messages.append((topic, key, json.loads(value)))
        on_delivery("boom" if self.fail_delivery else None, None)

    def poll(self, timeout):
        return 0

    def flush(self, timeout):
        return self.remaining


def _insts(*symbols):
    return sp.select(list(symbols) or None)


# --------------------------------------------------------------------------- enstrümanlar
def test_instruments_cover_config_and_kinds():
    insts = sp.instruments()
    by = {i.symbol: i for i in insts}
    assert {"USDTRY", "EURTRY", "THYAO", "XU100", "XAUUSD_OZ"} <= set(by)
    assert by["USDTRY"].kind == "fx" and by["THYAO"].kind == "stock"
    assert by["XU100"].kind == "index" and by["XAUUSD_OZ"].currency == "USD"
    assert "XAUTRY_GRAM" not in by  # türev, akışta yok


def test_select_validates_and_normalizes():
    assert [i.symbol for i in sp.select(["thyao.is", "USDTRY"])] == ["THYAO", "USDTRY"]
    with pytest.raises(ValueError, match="Bilinmeyen"):
        sp.select(["NOPE"])


# --------------------------------------------------------------------------- simülatör
def test_simulator_is_reproducible_and_positive():
    fixed = lambda: datetime(2026, 12, 1, 10, 0, tzinfo=UTC)  # noqa: E731
    a = sp.Simulator(_insts("THYAO", "USDTRY"), seed=7, now=fixed)
    b = sp.Simulator(_insts("THYAO", "USDTRY"), seed=7, now=fixed)
    ticks_a = [q for _ in range(20) for q in a.tick()]
    ticks_b = [q for _ in range(20) for q in b.tick()]
    assert ticks_a == ticks_b
    assert all(q.price > 0 and q.source == "simulated" and q.ts == "2026-12-01T10:00:00+00:00" for q in ticks_a)
    assert ticks_a[0].price != ticks_a[2].price  # fiyat oynuyor


def test_simulator_step_is_small():
    sim = sp.Simulator(_insts("THYAO"), seed=1)
    prev = sp.SEED_PRICES["THYAO"]
    for _ in range(200):
        p = sim.tick()[0].price
        assert abs(p / prev - 1) < 0.01
        prev = p


# --------------------------------------------------------------------------- yfinance
def _raw_1m(prices: dict[str, list[float]]):
    idx = pd.date_range("2026-12-01 10:00", periods=3, freq="min", tz="UTC", name="Datetime")
    cols = pd.MultiIndex.from_product([list(prices), ["Open", "High", "Low", "Close", "Volume"]])
    data = {}
    for tk, closes in prices.items():
        for f in ["Open", "High", "Low"]:
            data[(tk, f)] = closes
        data[(tk, "Close")] = closes
        data[(tk, "Volume")] = [0, 0, 0]
    return pd.DataFrame(data, index=idx, columns=cols)


def test_fetch_yfinance_takes_last_valid_close(monkeypatch):
    calls = []

    def fake_download(tickers, **kw):
        calls.append((tickers, kw))
        return _raw_1m({"THYAO.IS": [300.0, 301.0, np.nan], "USDTRY=X": [34.0, 34.1, 34.2]})

    monkeypatch.setattr(sp.yf, "download", fake_download)
    quotes = sp.fetch_yfinance(_insts("THYAO", "USDTRY", "GARAN"))
    assert len(calls) == 1 and calls[0][1]["interval"] == "1m"  # tek toplu istek
    by = {q.symbol: q for q in quotes}
    assert by["THYAO"].price == 301.0 and by["THYAO"].ts == "2026-12-01T10:01:00+00:00"
    assert by["USDTRY"].price == 34.2 and by["USDTRY"].source == "yfinance"
    assert "GARAN" not in by  # yanıtta yok, atlanır


def test_fetch_yfinance_empty_raises(monkeypatch):
    monkeypatch.setattr(sp.yf, "download", lambda *a, **k: pd.DataFrame())
    with pytest.raises(SourceError, match="boş"):
        sp.fetch_yfinance(_insts("THYAO"))
    monkeypatch.setattr(sp.yf, "download", lambda *a, **k: _raw_1m({"OTHER": [1.0, 1.0, 1.0]}))
    with pytest.raises(SourceError, match="hiçbir"):
        sp.fetch_yfinance(_insts("THYAO"))


# --------------------------------------------------------------------------- mesaj ve yayın
def test_quote_json_roundtrip():
    q = Quote("THYAO", "stock", 312.5, "TRY", "2026-12-01T10:15:00+00:00", "yfinance")
    assert json.loads(q.to_json()) == {"symbol": "THYAO", "kind": "stock", "price": 312.5, "currency": "TRY",
                                       "ts": "2026-12-01T10:15:00+00:00", "source": "yfinance"}


def test_publish_keys_by_symbol_and_counts():
    prod = FakeProducer()
    quotes = [Quote("A", "stock", 1.0, "TRY", "t", "simulated"), Quote("B", "fx", 2.0, "TRY", "t", "simulated")]
    assert sp.publish(prod, "topic", quotes) == 2
    assert [(t, k) for t, k, _ in prod.messages] == [("topic", b"A"), ("topic", b"B")]


def test_publish_logs_delivery_failures(caplog):
    prod = FakeProducer(fail_delivery=True, remaining=1)
    with caplog.at_level("ERROR"):
        sp.publish(prod, "t", [Quote("A", "stock", 1.0, "TRY", "t", "simulated")])
    assert "teslim hatası" in caplog.text and "teslim edilemedi" in caplog.text


# --------------------------------------------------------------------------- döngü
def test_run_simulate_publishes_each_iteration_and_sleeps_between():
    prod, sleeps = FakeProducer(), []
    n = sp.run("simulate", 5, _insts("THYAO", "USDTRY"), "t", iterations=3, seed=1, producer=prod,
               sleep=sleeps.append)
    assert n == 6 and len(prod.messages) == 6 and sleeps == [5, 5]


def test_run_rejects_fast_yfinance_interval():
    with pytest.raises(ValueError, match="en az 60"):
        sp.run("yfinance", 30, _insts("THYAO"), producer=FakeProducer())


def test_run_survives_transient_failure_then_gives_up(monkeypatch):
    seq = iter([SourceError("x"), [Quote("A", "stock", 1.0, "TRY", "t", "yfinance")]])

    def fake_fetch(insts):
        v = next(seq)
        if isinstance(v, Exception):
            raise v
        return v

    monkeypatch.setattr(sp, "fetch_yfinance", fake_fetch)
    prod = FakeProducer()
    assert sp.run("yfinance", 60, _insts("THYAO"), iterations=2, producer=prod, sleep=lambda s: None) == 1

    def always_fail(insts):
        raise SourceError("down")

    monkeypatch.setattr(sp, "fetch_yfinance", always_fail)
    with pytest.raises(RuntimeError, match="art arda 3"):
        sp.run("yfinance", 60, _insts("THYAO"), producer=prod, max_failures=3, sleep=lambda s: None)


def test_run_dry_run_prints_and_does_not_need_kafka(capsys, monkeypatch):
    monkeypatch.setattr(sp, "make_producer", lambda *a: pytest.fail("Kafka'ya bağlanmamalı"))
    n = sp.run("simulate", 1, _insts("THYAO"), iterations=1, dry_run=True, seed=3)
    out = capsys.readouterr().out.strip().splitlines()
    assert n == 1 and json.loads(out[0])["symbol"] == "THYAO"


def test_main_dry_run_exit_codes(capsys):
    assert sp.main(["--mode", "simulate", "--dry-run", "--iterations", "1", "--symbols", "USDTRY"]) == 0
    assert "USDTRY" in capsys.readouterr().out
    assert sp.main(["--mode", "yfinance", "--interval", "10", "--dry-run", "--iterations", "1"]) == 1
