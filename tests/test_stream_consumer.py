"""bvt.stream_consumer birim testleri: mesaj doğrulama, DB yazımı, offset sırası, döngü (Kafka/DB taklit)."""
import json
from contextlib import contextmanager

import pytest

from bvt import stream_consumer as sc
from bvt.stream_consumer import InvalidMessage

GOOD = {"symbol": "thyao", "kind": "stock", "price": 312.5, "currency": "TRY",
        "ts": "2026-12-01T10:15:00+00:00", "source": "yfinance"}


def _msg(payload, err=None):
    class M:
        def value(self):
            return payload if isinstance(payload, bytes) else json.dumps(payload).encode()

        def error(self):
            return err

        def topic(self):
            return "t"

        def partition(self):
            return 0

        def offset(self):
            return 1
    return M()


class Cur:
    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params):
        key = params[:2] + params[5:]
        self.rowcount = 0 if key in self.conn.keys else 1
        self.conn.keys.add(key)
        self.conn.events.append("insert")


class Conn:
    def __init__(self):
        self.keys, self.events = set(), []

    def cursor(self):
        return Cur(self)

    def commit(self):
        self.events.append("db_commit")


# --------------------------------------------------------------------------- parse_message
def test_parse_ok_uppercases_symbol():
    row = sc.parse_message(json.dumps(GOOD))
    assert row.symbol == "THYAO" and row.price == 312.5 and row.source == "yfinance"


@pytest.mark.parametrize("mutate", [
    lambda d: d.pop("price"),
    lambda d: d.update(price="abc"),
    lambda d: d.update(price=-1),
    lambda d: d.update(price=0),
    lambda d: d.update(price=float("inf")),
    lambda d: d.update(kind="crypto"),
    lambda d: d.update(ts="dün"),
    lambda d: d.update(ts="2026-12-01T10:15:00"),   # saat dilimi yok
    lambda d: d.update(symbol=""),
])
def test_parse_rejects_bad_payload(mutate):
    d = dict(GOOD)
    mutate(d)
    with pytest.raises(InvalidMessage):
        sc.parse_message(json.dumps(d, allow_nan=True))


@pytest.mark.parametrize("raw", [b"not json", b"[1,2]", b"", None])
def test_parse_rejects_non_object(raw):
    with pytest.raises(InvalidMessage):
        sc.parse_message(raw)


# --------------------------------------------------------------------------- process_batch
def test_process_batch_commits_offset_after_db_and_skips_bad():
    conn = Conn()
    msgs = [_msg(GOOD), _msg(b"bozuk"), _msg({**GOOD, "symbol": "GARAN"})]
    read, ins, skip = sc.process_batch(msgs, conn, lambda: conn.events.append("kafka_commit"))
    assert (read, ins, skip) == (3, 2, 1)
    assert conn.events[-2:] == ["db_commit", "kafka_commit"]   # offset DB'den sonra


def test_duplicate_message_not_counted_twice():
    conn = Conn()
    _, ins1, _ = sc.process_batch([_msg(GOOD)], conn, lambda: None)
    _, ins2, _ = sc.process_batch([_msg(GOOD)], conn, lambda: None)
    assert (ins1, ins2) == (1, 0)


def test_db_failure_does_not_commit_offset():
    class Boom(Conn):
        def commit(self):
            raise RuntimeError("db down")
    committed = []
    with pytest.raises(RuntimeError):
        sc.process_batch([_msg(GOOD)], Boom(), lambda: committed.append(1))
    assert committed == []


# --------------------------------------------------------------------------- run
class FakeConsumer:
    def __init__(self, batches):
        self.batches, self.commits, self.closed = list(batches), 0, False

    def consume(self, num_messages, timeout):
        return self.batches.pop(0) if self.batches else []

    def commit(self, asynchronous):
        assert asynchronous is False
        self.commits += 1

    def close(self):
        self.closed = True


def test_run_stops_at_max_messages_and_skips_kafka_errors():
    conn = Conn()

    @contextmanager
    def connect():
        yield conn

    err = _msg(b"x", err="broker down")
    consumer = FakeConsumer([[], [_msg(GOOD), err], [_msg({**GOOD, "symbol": "GARAN"})]])
    stats = sc.run(max_messages=2, consumer=consumer, connect=connect)
    assert stats == {"read": 2, "inserted": 2, "skipped": 0}
    assert consumer.commits == 2
    assert not consumer.closed   # dışarıdan verilen consumer'ı kapatmaz


def test_parse_args_defaults(monkeypatch):
    monkeypatch.delenv("KAFKA_TOPIC", raising=False)
    a = sc.parse_args([])
    assert a.topic == sc.DEFAULT_TOPIC and a.max_messages is None
