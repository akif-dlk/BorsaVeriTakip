"""Anlık fiyat consumer'ı: Kafka/Redpanda'daki fiyat mesajlarını `streaming.intraday_prices`'a yazar.

Teslim garantisi: at-least-once. Offset'ler YALNIZCA veritabanı commit'inden sonra işlenir; çökme olursa mesajlar
yeniden okunur ve `(symbol, ts, source)` birincil anahtarı + `ON CONFLICT DO NOTHING` sayesinde çoğalmaz.
Bozuk mesaj (geçersiz JSON/alan/fiyat) atlanıp sayılır, akışı durdurmaz. Pencere bazlı hareketli ortalamalar
(5 ve 15 dk) `streaming.intraday_moving_avg` görünümünde hesaplanır (bkz. sql/init/009_streaming_intraday.sql).

Kullanım:
    python -m bvt.stream_consumer                      # sürekli çalışır
    python -m bvt.stream_consumer --max-messages 100   # 100 mesajdan sonra çık (deneme)
"""
from __future__ import annotations

import argparse
import json
import logging
import math
import os
import sys
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from bvt.logging_setup import setup_logging
from bvt.stream_producer import DEFAULT_TOPIC, bootstrap_servers

log = logging.getLogger("bvt.stream_consumer")

GROUP_ID = "bvt-intraday-consumer"
KINDS = {"fx", "stock", "index", "gold"}
REQUIRED = ("symbol", "kind", "price", "currency", "ts", "source")
INSERT_SQL = (
    "INSERT INTO streaming.intraday_prices (symbol, ts, kind, price, currency, source) "
    "VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT (symbol, ts, source) DO NOTHING"
)


class InvalidMessage(ValueError):
    """Mesaj sözleşmeye uymuyor (atlanır)."""


@dataclass(frozen=True)
class PriceRow:
    symbol: str
    ts: str
    kind: str
    price: float
    currency: str
    source: str

    def params(self) -> tuple:
        return (self.symbol, self.ts, self.kind, self.price, self.currency, self.source)


def parse_message(value: bytes | str | None) -> PriceRow:
    """JSON mesajını doğrular. Geçersizse InvalidMessage."""
    try:
        d: Any = json.loads(value)
    except (ValueError, TypeError) as exc:
        raise InvalidMessage(f"geçersiz JSON: {exc}") from exc
    if not isinstance(d, dict):
        raise InvalidMessage("mesaj bir JSON nesnesi değil")
    missing = [k for k in REQUIRED if d.get(k) in (None, "")]
    if missing:
        raise InvalidMessage(f"eksik alan(lar): {missing}")
    if d["kind"] not in KINDS:
        raise InvalidMessage(f"bilinmeyen kind: {d['kind']!r}")
    try:
        price = float(d["price"])
    except (TypeError, ValueError) as exc:
        raise InvalidMessage(f"fiyat sayı değil: {d['price']!r}") from exc
    if not math.isfinite(price) or price <= 0:
        raise InvalidMessage(f"fiyat pozitif ve sonlu olmalı: {price}")
    ts = str(d["ts"])
    try:
        parsed = datetime.fromisoformat(ts)
    except ValueError as exc:
        raise InvalidMessage(f"ts ISO 8601 değil: {ts!r}") from exc
    if parsed.tzinfo is None:
        raise InvalidMessage(f"ts saat dilimi içermiyor: {ts!r}")
    return PriceRow(str(d["symbol"]).upper(), ts, d["kind"], price, str(d["currency"]), str(d["source"]))


def write_rows(conn, rows: Iterable[PriceRow]) -> int:
    """Satırları tek işlemde yazar ve commit eder. Gerçekten eklenen (çakışmayan) satır sayısını döner."""
    params = [r.params() for r in rows]
    if not params:
        return 0
    inserted = 0
    with conn.cursor() as cur:
        for p in params:
            cur.execute(INSERT_SQL, p)
            inserted += max(cur.rowcount, 0)
    conn.commit()
    return inserted


def process_batch(messages: list, conn, commit: Callable[[], None]) -> tuple[int, int, int]:
    """Bir mesaj grubunu yazar; (okunan, eklenen, atlanan) döner. Offset commit'i DB commit'inden SONRA yapılır."""
    rows, skipped = [], 0
    for m in messages:
        try:
            rows.append(parse_message(m.value()))
        except InvalidMessage as exc:
            skipped += 1
            log.warning("mesaj atlandı (%s [%s]@%s): %s", m.topic(), m.partition(), m.offset(), exc)
    inserted = write_rows(conn, rows)
    commit()
    return len(messages), inserted, skipped


def make_consumer(topic: str, servers: str | None = None, group_id: str = GROUP_ID):
    from confluent_kafka import Consumer

    c = Consumer({
        "bootstrap.servers": servers or bootstrap_servers(),
        "group.id": group_id,
        "client.id": "bvt-price-consumer",
        "enable.auto.commit": False,      # offset'i DB commit'inden sonra biz işleriz
        "auto.offset.reset": "earliest",
    })
    c.subscribe([topic])
    return c


def run(topic: str = DEFAULT_TOPIC, batch_size: int = 500, poll_timeout: float = 1.0,
        max_messages: int | None = None, consumer=None, connect=None) -> dict[str, int]:
    """Konuyu tüketip tabloya yazar. `max_messages` doluncaya (None = sonsuz) kadar çalışır.

    DB hatasında offset commit edilmediğinden grup yeniden okunur (süreç hata ile çıkar, compose yeniden başlatır).
    """
    from bvt import db

    own = consumer is None
    consumer = consumer or make_consumer(topic)
    connect = connect or db.connect
    stats = {"read": 0, "inserted": 0, "skipped": 0}
    try:
        with connect() as conn:
            while max_messages is None or stats["read"] < max_messages:
                want = batch_size if max_messages is None else min(batch_size, max_messages - stats["read"])
                good = []
                for m in consumer.consume(num_messages=want, timeout=poll_timeout):
                    if m.error():
                        log.warning("Kafka hatası: %s", m.error())
                    else:
                        good.append(m)
                if not good:
                    continue
                read, ins, skip = process_batch(good, conn, lambda: consumer.commit(asynchronous=False))
                stats["read"] += read
                stats["inserted"] += ins
                stats["skipped"] += skip
                log.info("grup: %d okundu, %d eklendi, %d atlandı", read, ins, skip)
    finally:
        if own:
            consumer.close()
    return stats


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Fiyat konusunu streaming.intraday_prices'a yazar.")
    p.add_argument("--topic", default=os.getenv("KAFKA_TOPIC", DEFAULT_TOPIC))
    p.add_argument("--batch-size", type=int, default=int(os.getenv("CONSUMER_BATCH_SIZE", "500")))
    p.add_argument("--max-messages", type=int, help="Bu kadar mesajdan sonra çık (varsayılan: sürekli)")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    setup_logging()
    args = parse_args(argv)
    try:
        stats = run(args.topic, args.batch_size, max_messages=args.max_messages)
        log.info("bitti: %s", stats)
    except KeyboardInterrupt:
        log.info("durduruldu")
    except Exception as exc:  # noqa: BLE001
        log.error("Consumer başarısız: %s", exc)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
