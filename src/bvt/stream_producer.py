"""Anlık (dakikalık) fiyat producer'ı: izlenen enstrümanların son fiyatını Kafka/Redpanda'ya yazar.

İki kaynak modu:

- `yfinance`: tüm semboller TEK toplu istekle (`interval=1m`) çekilir; her enstrümanın son dakikalık kapanışı
  mesaj olur. Kullanım koşulları gereği döngü aralığı en az 60 sn'dir (dakikada en fazla 1 istek). Geçici
  hata/boş yanıt döngüyü düşürmez (o dakika atlanır); art arda `max_failures` hatadan sonra çıkılır.
- `simulate`: yfinance'e hiç gitmeden, rastgele yürüyüşle (geometrik) sahte fiyat üretir. Piyasa kapalıyken
  (hafta sonu/gece) ya da çevrimdışı geliştirmede akışı canlı tutmak içindir; mesajlarda `source=simulated`.

Mesaj (JSON, anahtar = sembol; aynı sembol hep aynı bölüme gider, sıra korunur):
    {"symbol": "THYAO", "kind": "stock", "price": 312.5, "currency": "TRY",
     "ts": "2026-12-01T10:15:00+00:00", "source": "yfinance"}
`ts` kaynağın fiyat zaman damgasıdır (UTC); simülasyonda üretim zamanıdır.

Kullanım:
    python -m bvt.stream_producer --mode simulate --interval 5          # yerel deneme, 5 sn'de bir
    python -m bvt.stream_producer --mode yfinance                       # dakikada bir gerçek fiyat
    python -m bvt.stream_producer --dry-run --iterations 1 --mode simulate   # Kafka'ya yazmadan yazdır
"""
from __future__ import annotations

import argparse
import json
import logging
import math
import os
import random
import sys
import time
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from typing import Protocol

import pandas as pd
import yfinance as yf

from bvt import config
from bvt.logging_setup import setup_logging

log = logging.getLogger("bvt.stream_producer")

DEFAULT_TOPIC = "bvt.prices.intraday"
DEFAULT_BOOTSTRAP = "localhost:19092"  # Redpanda'nın host'a açılan dış dinleyicisi (bkz. docker-compose.yml)
MIN_YF_INTERVAL = 60.0  # yfinance: dakikada en fazla 1 istek
# Simülasyonun başlangıç fiyatları (yaklaşık; yalnızca gerçekçi büyüklük için). Yoksa 100 alınır.
SEED_PRICES = {
    "USDTRY": 34.5, "EURTRY": 36.5, "XAUUSD_OZ": 2650.0, "XAUTRY_GRAM": 2940.0,
    "THYAO": 300.0, "GARAN": 130.0, "ASELS": 190.0, "BIMAS": 520.0, "KCHOL": 170.0,
    "SISE": 45.0, "TUPRS": 170.0, "AKBNK": 65.0, "XU100": 9800.0,
}
SIM_VOLATILITY = 0.0008  # dakikalık getirinin standart sapması (~%0,08)


@dataclass(frozen=True)
class Instrument:
    symbol: str      # akıştaki ad (THYAO, USDTRY, XAUUSD_OZ ...)
    ticker: str      # yfinance ticker'ı
    kind: str        # fx | stock | index | gold
    currency: str


@dataclass(frozen=True)
class Quote:
    symbol: str
    kind: str
    price: float
    currency: str
    ts: str          # ISO 8601, UTC
    source: str      # yfinance | simulated

    def to_json(self) -> bytes:
        return json.dumps(asdict(self), separators=(",", ":"), ensure_ascii=False).encode()


def instruments() -> list[Instrument]:
    """İzlenen tüm enstrümanlar. Gram altın akışta yoktur (türev; tüketici ons × USDTRY'den hesaplar)."""
    out = [Instrument(sym, tk, "fx", "TRY") for sym, tk in config.FX_PAIRS.items()]
    out += [Instrument(t.upper().removesuffix(".IS"), t, "stock", "TRY") for t in config.BIST_TICKERS]
    out.append(Instrument(config.BIST_INDEX.upper().removesuffix(".IS"), config.BIST_INDEX, "index", "TRY"))
    out.append(Instrument("XAUUSD_OZ", config.GOLD_OUNCE, "gold", "USD"))
    return out


def select(symbols: list[str] | None) -> list[Instrument]:
    """CLI'dan gelen sembolleri doğrular. Bilinmeyen sembol varsa ValueError."""
    universe = {i.symbol: i for i in instruments()}
    if not symbols:
        return list(universe.values())
    wanted = [s.upper().removesuffix(".IS") for s in symbols]
    unknown = sorted(set(wanted) - set(universe))
    if unknown:
        raise ValueError(f"Bilinmeyen sembol(ler): {unknown}. Geçerli: {sorted(universe)}")
    return [universe[s] for s in wanted]


# --------------------------------------------------------------------------- kaynaklar
class SourceError(RuntimeError):
    """Kaynaktan hiç fiyat alınamadı (bu dakika atlanır)."""


def _iso(ts) -> str:
    t = pd.Timestamp(ts)
    t = t.tz_localize("UTC") if t.tzinfo is None else t.tz_convert("UTC")
    return t.isoformat()


def fetch_yfinance(insts: list[Instrument]) -> list[Quote]:
    """Tek toplu istekle her enstrümanın son dakikalık kapanışını döndürür. Hiç fiyat yoksa SourceError."""
    from bvt.fetch_common import ticker_frame

    raw = yf.download([i.ticker for i in insts], period="1d", interval="1m", group_by="ticker",
                      auto_adjust=False, actions=False, progress=False, threads=False)
    if raw is None or raw.empty:
        raise SourceError("yfinance boş veri döndü")
    quotes = []
    for inst in insts:
        sub = ticker_frame(raw, inst.ticker)
        close = sub["close"].dropna() if sub is not None and "close" in sub else pd.Series(dtype=float)
        close = close[close > 0]
        if close.empty:
            log.debug("%s: son dakikada fiyat yok", inst.symbol)
            continue
        quotes.append(Quote(inst.symbol, inst.kind, round(float(close.iloc[-1]), 6), inst.currency,
                            _iso(close.index[-1]), "yfinance"))
    if not quotes:
        raise SourceError("yfinance yanıtında hiçbir enstrüman için fiyat yok")
    return quotes


class Simulator:
    """Geometrik rastgele yürüyüş: p' = p·exp(σ·N(0,1)). Aynı `seed` aynı diziyi üretir."""

    def __init__(self, insts: list[Instrument], seed: int | None = None, volatility: float = SIM_VOLATILITY,
                 now: Callable[[], datetime] = lambda: datetime.now(UTC)):
        self._rng = random.Random(seed)
        self._vol = volatility
        self._now = now
        self._prices = {i.symbol: SEED_PRICES.get(i.symbol, 100.0) for i in insts}
        self._insts = insts

    def tick(self) -> list[Quote]:
        ts = self._now().isoformat()
        out = []
        for inst in self._insts:
            self._prices[inst.symbol] *= math.exp(self._rng.gauss(0.0, self._vol))
            out.append(Quote(inst.symbol, inst.kind, round(self._prices[inst.symbol], 6), inst.currency, ts,
                             "simulated"))
        return out


# --------------------------------------------------------------------------- Kafka
class Producer(Protocol):
    def produce(self, topic: str, value: bytes, key: bytes, on_delivery: Callable) -> None: ...
    def poll(self, timeout: float) -> int: ...
    def flush(self, timeout: float) -> int: ...


def bootstrap_servers() -> str:
    return os.getenv("KAFKA_BOOTSTRAP_SERVERS", DEFAULT_BOOTSTRAP)


def make_producer(servers: str | None = None) -> Producer:
    """confluent-kafka Producer'ı: idempotent ve acks=all (yeniden denemede kopya/kayıp olmaz)."""
    from confluent_kafka import Producer as KafkaProducer

    return KafkaProducer({
        "bootstrap.servers": servers or bootstrap_servers(),
        "client.id": "bvt-price-producer",
        "enable.idempotence": True,   # yeniden denemede kopya mesaj oluşmaz
        "acks": "all",
        "linger.ms": 50,
    })


def publish(producer: Producer, topic: str, quotes: Iterable[Quote]) -> int:
    """Fiyatları konuya yazar ve teslim onaylarını bekler. Teslim edilemeyen mesaj sayısını loglar.

    Döndürülen değer: kuyruğa alınan mesaj sayısı.
    """
    failed: list[str] = []

    def on_delivery(err, msg):
        if err is not None:
            failed.append(str(err))

    n = 0
    for q in quotes:
        producer.produce(topic, q.to_json(), q.symbol.encode(), on_delivery)
        producer.poll(0)
        n += 1
    remaining = producer.flush(10.0)
    if remaining:
        log.error("%d mesaj 10 sn içinde teslim edilemedi", remaining)
    if failed:
        log.error("%d mesajda teslim hatası: %s", len(failed), failed[0])
    return n


# --------------------------------------------------------------------------- döngü
def run(mode: str, interval: float, insts: list[Instrument], topic: str = DEFAULT_TOPIC,
        iterations: int | None = None, dry_run: bool = False, max_failures: int = 5, seed: int | None = None,
        producer: Producer | None = None, sleep=time.sleep) -> int:
    """Her `interval` sn'de bir fiyat üretip yayınlar; `iterations` kadar (None = sonsuz). Mesaj sayısı döner.

    Art arda `max_failures` kaynak hatasında RuntimeError fırlatır (süreç yeniden başlatılabilsin).
    """
    if mode == "yfinance" and interval < MIN_YF_INTERVAL:
        raise ValueError(f"yfinance modunda aralık en az {MIN_YF_INTERVAL:.0f} sn olmalı (dakikada en fazla 1 istek)")
    sim = Simulator(insts, seed=seed) if mode == "simulate" else None
    if producer is None and not dry_run:
        producer = make_producer()

    total = failures = i = 0
    while iterations is None or i < iterations:
        if i:
            sleep(interval)
        i += 1
        try:
            quotes = sim.tick() if sim else fetch_yfinance(insts)
        except Exception as exc:  # noqa: BLE001 - tek dakikalık hata akışı durdurmamalı
            failures += 1
            log.warning("Fiyat alınamadı (%d/%d): %s", failures, max_failures, exc)
            if failures >= max_failures:
                raise RuntimeError(f"art arda {failures} kaynak hatası; çıkılıyor") from exc
            continue
        failures = 0
        if dry_run:
            for q in quotes:
                print(q.to_json().decode())
            total += len(quotes)
        else:
            total += publish(producer, topic, quotes)
        log.info("döngü %d: %d fiyat %s", i, len(quotes), "yazdırıldı" if dry_run else f"-> {topic}")
    return total


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Anlık fiyatları Kafka/Redpanda'ya yayınlar.")
    p.add_argument("--mode", choices=["yfinance", "simulate"], default=os.getenv("STREAM_MODE", "yfinance"))
    p.add_argument("--interval", type=float, default=float(os.getenv("STREAM_INTERVAL_SECONDS", "60")),
                   help="Döngü aralığı (sn); yfinance modunda en az 60")
    p.add_argument("--topic", default=os.getenv("KAFKA_TOPIC", DEFAULT_TOPIC))
    p.add_argument("--symbols", nargs="+", help="Yalnızca bu semboller; varsayılan: hepsi")
    p.add_argument("--iterations", type=int, help="Bu kadar döngüden sonra dur (varsayılan: sonsuz)")
    p.add_argument("--seed", type=int, help="Simülasyon tohumu (tekrarlanabilir dizi)")
    p.add_argument("--dry-run", action="store_true", help="Kafka'ya yazma, mesajları yazdır")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    setup_logging()
    args = parse_args(argv)
    try:
        run(args.mode, args.interval, select(args.symbols), args.topic, args.iterations, args.dry_run,
            seed=args.seed)
    except KeyboardInterrupt:
        log.info("durduruldu")
    except Exception as exc:  # noqa: BLE001
        log.error("Producer başarısız: %s", exc)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
