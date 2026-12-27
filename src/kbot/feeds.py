"""BTC spot prices from the larger BRTI constituent exchanges.

BRTI itself isn't freely streamed, so we use exchange prices as a proxy.

Coinbase is the primary source, read from its public WebSocket `matches`
feed (median delay ~6 ms). One process shares a single socket across every
coin. Its REST ticker is CDN-cached and can be 0.5-2 s stale, which is enough
to manufacture fake "edges" against Kalshi, so REST is only a fallback.
Kraken and Bitstamp REST prices act as a sanity check for Bitcoin.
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
    """Latest trade price for one product, fed by the shared Coinbase socket."""

    def __init__(self, product: str = "BTC-USD") -> None:
        self.product = product
        self.price: float | None = None
        self.ts: float = 0.0

    def age(self, now: float | None = None) -> float:
        return float("inf") if self.price is None else (now or time.time()) - self.ts

    def start(self) -> None:
        _coinbase_hub.watch(self)

    async def stop(self) -> None:
        _coinbase_hub.unwatch(self)

    def handle(self, raw: str | bytes) -> None:
        msg = json.loads(raw)
        if msg.get("type") in ("match", "last_match") and msg.get("product_id") == self.product:
            self.price = float(msg["price"])
            self.ts = time.time()


class _CoinbaseHub:
    """One public Coinbase websocket for every coin this process watches."""

    def __init__(self) -> None:
        self._subs: dict[str, list[CoinbaseStream]] = {}
        self._task: asyncio.Task | None = None

    def watch(self, stream: CoinbaseStream) -> None:
        group = self._subs.setdefault(stream.product, [])
        if stream not in group:
            group.append(stream)
        task = self._task
        if task is None or task.done():
            self._task = asyncio.create_task(self._run())

    def unwatch(self, stream: CoinbaseStream) -> None:
        group = self._subs.get(stream.product)
        if not group or stream not in group:
            return
        group.remove(stream)
        if not group:
            self._subs.pop(stream.product, None)

    def _apply(self, raw: str | bytes) -> None:
        try:
            msg = json.loads(raw)
            if msg.get("type") == "error":
                log.warning("coinbase stream error: %s %s", msg.get("message", ""), msg.get("reason", ""))
                return
            if msg.get("type") not in ("match", "last_match"):
                return
            group = self._subs.get(msg.get("product_id"))
            if not group:
                return
            price = float(msg["price"])
        except (json.JSONDecodeError, KeyError, TypeError, ValueError):
            return
        ts = time.time()
        for stream in group:
            stream.price = price
            stream.ts = ts

    async def _run(self) -> None:
        import websockets

        backoff = 1.0
        try:
            while self._subs:
                try:
                    async with websockets.connect(COINBASE_WS, ping_interval=20, max_size=2**20) as ws:
                        subscribed: set[str] = set()
                        log.info("coinbase stream connected")
                        backoff = 1.0
                        while self._subs:
                            new = [p for p in self._subs if p not in subscribed]
                            if new:
                                await ws.send(json.dumps({
                                    "type": "subscribe", "product_ids": new, "channels": ["matches"],
                                }))
                                subscribed.update(new)
                                log.info("coinbase stream watching %s", ", ".join(sorted(subscribed)))
                            try:
                                raw = await asyncio.wait_for(ws.recv(), timeout=1.0)
                            except asyncio.TimeoutError:
                                continue
                            self._apply(raw)
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    if not self._subs:
                        break
                    log.warning("coinbase stream dropped (%s); reconnecting in %.0fs", e, backoff)
                    await asyncio.sleep(backoff)
                    backoff = min(backoff * 2, 30.0)
        finally:
            # A coin can subscribe in the gap between "nothing left" and this
            # task actually finishing. Restart instead of dropping that coin.
            if self._task is asyncio.current_task():
                self._task = None
            if self._subs and self._task is None:
                self._task = asyncio.create_task(self._run())


_coinbase_hub = _CoinbaseHub()

CANDLES_15M = "https://api.exchange.coinbase.com/products/BTC-USD/candles"


def completed_closes(rows: list, end: int) -> list[float]:
    """Closes of candles that finished at or before `end`, oldest first.

    The newest candle must be the one that ends at `end`. If Coinbase has not
    published it yet, return nothing so the caller retries instead of judging
    the previous quarter-hour and keeping that answer.

    Coinbase leaves out quarter-hours without a trade. The price did not move in
    those, so they repeat the close before them; "an hour ago" then stays 4 closes back.
    """
    closed = [row for row in rows if isinstance(row, list) and len(row) >= 5 and int(row[0]) + 900 <= end]
    closed.sort(key=lambda row: int(row[0]))
    if not closed or int(closed[-1][0]) + 900 < end:
        return []
    closes = [float(closed[0][4])]
    for before, row in zip(closed, closed[1:]):
        missing = (int(row[0]) - int(before[0])) // 900 - 1
        closes.extend([closes[-1]] * missing)
        closes.append(float(row[4]))
    return closes


async def closes_15m_before(http: httpx.AsyncClient, open_ts: float, count: int = 40,
                            product: str = "BTC-USD") -> list[float]:
    """Completed Coinbase 15-minute closes ending at `open_ts`, oldest first."""
    end = int(open_ts) // 900 * 900
    start = end - count * 900
    r = await http.get(CANDLES_15M.replace("BTC-USD", product), params={
        "granularity": 900,
        "start": datetime.fromtimestamp(start, timezone.utc).isoformat(),
        # `end` equal to the boundary omits the candle that just closed for some
        # products (HYPE did this). Ask through the next bucket; completed_closes
        # throws that unfinished candle away.
        "end": datetime.fromtimestamp(end + 900, timezone.utc).isoformat(),
    })
    r.raise_for_status()
    return completed_closes(r.json(), end)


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
