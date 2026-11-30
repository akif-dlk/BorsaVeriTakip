"""bvt.fetch_common birim testleri: üç çekicinin paylaştığı indirme, doğrulama, parçalama ve yükleme kuralları."""
import argparse
from contextlib import contextmanager
from datetime import date

import numpy as np
import pandas as pd
import pytest

from bvt import db, fetch_common
from bvt.fetch_common import FetchError
from bvt.raw_loader import FX_RATES, LoadResult
from conftest import FakeConn


def _raw(tickers, days=2):
    idx = pd.date_range("2024-01-02", periods=days, freq="B", name="Date")
    cols = pd.MultiIndex.from_product([tickers, ["Open", "High", "Low", "Close", "Adj Close"]])
    return pd.DataFrame(np.tile([1.0, 2.0, 0.5, 1.5, 1.4], (days, len(tickers))), index=idx, columns=cols)


def _fx(rows):
    return pd.DataFrame(rows, columns=["pair", "rate_date", "source", "open", "high", "low", "close"])


# --------------------------------------------------------------------------- yfinance
def test_download_daily_end_inclusive_and_bulk(monkeypatch):
    calls = []

    def fake_download(tickers, **kwargs):
        calls.append((tickers, kwargs))
        return _raw(tickers)

    monkeypatch.setattr(fetch_common.yf, "download", fake_download)
    fetch_common.download_daily(("A", "B"), date(2024, 1, 2), date(2024, 1, 3))
    assert len(calls) == 1 and calls[0][0] == ["A", "B"]
    assert calls[0][1]["end"] == "2024-01-04" and calls[0][1]["auto_adjust"] is False
    assert calls[0][1]["threads"] is False


def test_download_daily_retries_empty_then_gives_up(monkeypatch):
    calls = []
    monkeypatch.setattr(fetch_common.yf, "download", lambda *a, **k: calls.append(1) or pd.DataFrame())
    monkeypatch.setattr("bvt.retry.time.sleep", lambda s: None)
    with pytest.raises(FetchError, match="boş veri"):
        fetch_common.download_daily(["A"], date(2024, 1, 2), date(2024, 1, 3))
    assert len(calls) == 4


def test_ticker_frame_multiindex_flat_and_missing():
    raw = _raw(["A", "B"])
    sub = fetch_common.ticker_frame(raw, "B")
    assert list(sub.columns) == ["open", "high", "low", "close", "adj_close"]
    assert fetch_common.ticker_frame(raw, "C") is None
    flat = fetch_common.ticker_frame(_raw(["A"]).droplevel(0, axis=1), "anything")
    assert "adj_close" in flat.columns and len(flat) == 2


# --------------------------------------------------------------------------- doğrulama
def test_clean_ohlc_rules():
    d1, d2, d3 = date(2024, 1, 2), date(2024, 1, 3), date(2024, 1, 4)
    df = _fx([
        ("USDTRY", d2, "yfinance", 30.0, 29.0, 31.0, 30.5),           # high < low -> OHLC boşalır
        ("USDTRY", d1, "yfinance", 30.0, 31.0, 29.0, 30.1234567),     # yuvarlanır
        ("USDTRY", d3, "yfinance", None, None, None, -1.0),           # negatif kapanış -> atılır
        ("USDTRY", d1, "yfinance", 30.0, 31.0, 29.0, 30.2),           # tekrar -> sonuncusu kalır
        ("EURTRY", d1, "yfinance", float("nan"), 34.0, 32.0, 33.0),   # NaN -> None
    ])
    out = fetch_common.clean_ohlc(df, ["pair", "rate_date", "source"], sort_by=["pair", "rate_date"])
    assert list(zip(out.pair, out.rate_date, strict=True)) == [("EURTRY", d1), ("USDTRY", d1), ("USDTRY", d2)]
    assert out.loc[1, "close"] == pytest.approx(30.2)
    assert out.loc[2, ["open", "high", "low"]].tolist() == [None, None, None] and out.loc[2, "close"] == 30.5
    assert out.loc[0, "open"] is None


def test_clean_ohlc_empty_passthrough():
    empty = _fx([])
    assert fetch_common.clean_ohlc(empty, ["pair"]) is empty


def test_concat_or_empty():
    cols = ["a", "b"]
    assert list(fetch_common.concat_or_empty([], cols).columns) == cols
    out = fetch_common.concat_or_empty([pd.DataFrame(columns=cols), pd.DataFrame({"a": [1], "b": [2]})], cols)
    assert len(out) == 1


# --------------------------------------------------------------------------- orkestrasyon
def test_iter_chunks_pauses_between_requests_only():
    seen, sleeps = [], []

    def fetch(s, e):
        seen.append((s, e))
        return pd.DataFrame({"x": [1]})

    frames = list(fetch_common.iter_chunks(date(2024, 1, 1), date(2024, 1, 10), fetch, chunk_days=4,
                                           pause=2.0, sleep=sleeps.append))
    assert seen == [(date(2024, 1, 1), date(2024, 1, 4)), (date(2024, 1, 5), date(2024, 1, 8)),
                    (date(2024, 1, 9), date(2024, 1, 10))]
    assert sleeps == [2.0, 2.0] and len(frames) == 3


def test_iter_chunks_short_empty_chunk_skipped_long_raises():
    def fetch(s, e):
        raise FetchError("veri yok")

    assert list(fetch_common.iter_chunks(date(2024, 1, 6), date(2024, 1, 7), fetch, pause=0)) == []
    with pytest.raises(FetchError):
        list(fetch_common.iter_chunks(date(2024, 1, 1), date(2024, 1, 31), fetch, pause=0))


def test_iter_chunks_does_not_swallow_other_errors():
    def fetch(s, e):
        raise ValueError("programlama hatası")

    with pytest.raises(ValueError):
        list(fetch_common.iter_chunks(date(2024, 1, 6), date(2024, 1, 7), fetch, pause=0))


class RunConn(FakeConn):
    def __init__(self):
        super().__init__()
        self.rollbacks = 0

    def rollback(self):
        self.rollbacks += 1


@pytest.fixture
def tracked_db(monkeypatch):
    conn, runs = RunConn(), []

    @contextmanager
    def fake_connect():
        yield conn

    monkeypatch.setattr(db, "connect", fake_connect)
    monkeypatch.setattr(db, "start_run", lambda c, source, s, e: runs.append(["start", source, s, e]) or 7)
    monkeypatch.setattr(db, "finish_run", lambda c, run_id, status, result=None, error=None:
                        runs.append(["finish", run_id, status, result, error]))
    return conn, runs


def _fx_frame(day):
    return fetch_common.clean_ohlc(_fx([("USDTRY", day, "yfinance", 30.0, 31.0, 29.0, 30.5)]),
                                   ["pair", "rate_date", "source"])


def test_tracked_load_success(tracked_db):
    conn, runs = tracked_db
    conn.returning = [True]  # her parça tek satır; sahte imleç kopyaları birikimli tutar
    total = fetch_common.tracked_load("fx", FX_RATES, date(2024, 1, 1), date(2024, 1, 3),
                                      [_fx_frame(date(2024, 1, 2)), _fx_frame(date(2024, 1, 3))])
    assert total.inserted == 2
    assert runs[0] == ["start", "fx", date(2024, 1, 1), date(2024, 1, 3)]
    assert runs[-1][:3] == ["finish", 7, "success"] and conn.rollbacks == 0


def test_tracked_load_failure_marks_run_failed_and_reraises(tracked_db):
    conn, runs = tracked_db

    def frames():
        yield _fx_frame(date(2024, 1, 2))
        raise FetchError("hız sınırı")

    with pytest.raises(FetchError):
        fetch_common.tracked_load("fx", FX_RATES, date(2024, 1, 1), date(2024, 1, 3), frames())
    status, result, error = runs[-1][2:]
    assert status == "failed" and "hız sınırı" in error
    assert isinstance(result, LoadResult) and result.inserted == 1  # ilk parça kalıcı
    assert conn.rollbacks == 1


def test_print_dry_run(capsys):
    df = pd.DataFrame({"symbol": ["A", "A", "B"], "close": [1, 2, 3]})
    assert fetch_common.print_dry_run(df, "symbol") == 3
    assert "symbol" in capsys.readouterr().out


# --------------------------------------------------------------------------- CLI
def _parser(**kw):
    p = argparse.ArgumentParser()
    fetch_common.add_window_args(p, **kw)
    return p


def test_window_args_defaults_and_chunk_option():
    p = _parser()
    args = fetch_common.resolve_window(p, p.parse_args(["--end", "2024-03-31", "--days", "10"]))
    assert args.start == date(2024, 3, 21) and not args.dry_run and not hasattr(args, "chunk_days")
    p = _parser(chunk_days=90)
    assert p.parse_args([]).chunk_days == 90


def test_window_args_reject_inverted_range():
    p = _parser()
    with pytest.raises(SystemExit):
        fetch_common.resolve_window(p, p.parse_args(["--start", "2024-04-01", "--end", "2024-03-01"]))
