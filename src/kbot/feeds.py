"""BTC spot prices from the larger BRTI constituent exchanges.

BRTI itself isn't freely streamed, so we use exchange prices as a proxy.

Coinbase is the primary source, read from its public WebSocket `matches`
feed (median delay ~6 ms). Its REST ticker is CDN-cached and can be 0.5-2 s
stale, which is enough to manufacture fake "edges" against Kalshi, so REST is
only a fallback. Kraken and Bitstamp REST prices act as a sanity check.
"""

from __future__ import annotations

import asyncio
import json
import logging
import statistics
import time
from dataclasses import dataclass
from datetime import datetime, timezone

import httpx

log = logging.getLogger("kbot.feeds")

COINBASE_WS = "wss://ws-feed.exchange.coinbase.com"

SOURCES = {
    "coinbase": ("https://api.exchange.coinbase.com/products/BTC-USD/ticker", lambda j: float(j["price"])),
    "kraken": (
        "https://api.kraken.com/0/public/Ticker?pair=XBTUSD",
        lambda j: float(next(iter(j["result"].values()))["c"][0]),
    ),
    "bitstamp": ("https://www.bitstamp.net/api/v2/ticker/btcusd/", lambda j: float(j["last"])),
}

STREAM_MAX_AGE = 2.0  # seconds before the stream price counts as stale
MAX_DEVIATION = 0.005  # stream vs. REST median; beyond this, distrust the stream


@dataclass(frozen=True)
class SpotTick:
    price: float
    ts: float
    sources: dict[str, float]
    primary: str  # "coinbase_ws" or "median"


def combine(stream_price: float | None, stream_age: float, rest: dict[str, float], now: float) -> SpotTick | None:
    """Prefer a fresh Coinbase stream price; fall back to the REST median."""
    rest_median = statistics.median(rest.values()) if rest else None
    if stream_price is not None and stream_age <= STREAM_MAX_AGE:
        if rest_median is None or abs(stream_price / rest_median - 1) <= MAX_DEVIATION:
            return SpotTick(stream_price, now, {**rest, "coinbase_ws": stream_price}, "coinbase_ws")
        log.warning("coinbase stream %.2f disagrees with REST median %.2f; using median", stream_price, rest_median)
    if rest_median is None:
        return None
    return SpotTick(rest_median, now, rest, "median")


class CoinbaseStream:
    """Keeps the latest trade price (BTC-USD unless told otherwise) from Coinbase's public feed."""

    def __init__(self, product: str = "BTC-USD") -> None:
        self.product = product
        self.price: float | None = None
        self.ts: float = 0.0
        self._task: asyncio.Task | None = None

    def age(self, now: float | None = None) -> float:
        return float("inf") if self.price is None else (now or time.time()) - self.ts

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass

    def handle(self, raw: str | bytes) -> None:
        msg = json.loads(raw)
        if msg.get("type") in ("match", "last_match") and msg.get("product_id") == self.product:
            self.price = float(msg["price"])
            self.ts = time.time()

    async def _run(self) -> None:
        import websockets

        backoff = 1.0
        sub = {"type": "subscribe", "product_ids": [self.product], "channels": ["matches"]}
        while True:
            try:
                async with websockets.connect(COINBASE_WS, ping_interval=20, max_size=2**20) as ws:
                    await ws.send(json.dumps(sub))
                    log.info("coinbase stream connected")
                    backoff = 1.0
                    async for raw in ws:
                        self.handle(raw)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.warning("coinbase stream dropped (%s); reconnecting in %.0fs", e, backoff)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 30.0)


CANDLES_15M = "https://api.exchange.coinbase.com/products/BTC-USD/candles"


async def closes_15m_before(http: httpx.AsyncClient, open_ts: float, count: int = 40,
                            product: str = "BTC-USD") -> list[float]:
    """Completed Coinbase 15-minute closes ending at `open_ts`, oldest first."""
    end = int(open_ts) // 900 * 900
    start = end - count * 900
    r = await http.get(CANDLES_15M.replace("BTC-USD", product), params={
        "granularity": 900,
        "start": datetime.fromtimestamp(start, timezone.utc).isoformat(),
        "end": datetime.fromtimestamp(end, timezone.utc).isoformat(),
    })
    r.raise_for_status()
    rows = [row for row in r.json() if int(row[0]) + 900 <= end]  # [time, low, high, open, close, vol]
    return [float(row[4]) for row in sorted(rows, key=lambda x: x[0])]


class SpotFeed:
    def __init__(self, timeout: float = 2.0, use_stream: bool = True, product: str = "BTC-USD") -> None:
        self.http = httpx.AsyncClient(timeout=timeout, headers={"User-Agent": "kbot/0.2"})
        self.product = product
        self.stream = CoinbaseStream(product) if use_stream else None
        self.last: SpotTick | None = None

    def start(self) -> None:
        if self.stream:
            self.stream.start()

    async def close(self) -> None:
        if self.stream:
            await self.stream.stop()
        await self.http.aclose()

    async def _one(self, name: str) -> tuple[str, float] | None:
        url, parse = SOURCES[name]
        url = url.replace("BTC-USD", self.product)
        try:
            r = await self.http.get(url)
            r.raise_for_status()
            return name, parse(r.json())
        except Exception:
            return None

    async def poll(self) -> SpotTick | None:
        stream_fresh = self.stream is not None and self.stream.age() <= STREAM_MAX_AGE
        # With a fresh stream, Coinbase REST adds nothing but a stale quote.
        names = [n for n in SOURCES if not (stream_fresh and n == "coinbase")]
        if self.product != "BTC-USD":  # Kraken and Bitstamp are set up for Bitcoin only
            names = [n for n in names if n == "coinbase"]
        results = await asyncio.gather(*(self._one(n) for n in names))
        rest = {n: p for n, p in (r for r in results if r) if p > 0}
        now = time.time()
        tick = combine(
            self.stream.price if self.stream else None,
            self.stream.age(now) if self.stream else float("inf"),
            rest,
            now,
        )
        if tick:
            self.last = tick
        return tick

    def age(self, now: float | None = None) -> float:
        if self.last is None:
            return float("inf")
        return (now or time.time()) - self.last.ts
