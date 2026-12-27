"""Live Kalshi prices for one market, kept in memory from the order-book stream.

Read only: it subscribes to public price updates and has no order code. The stream
needs the read-only API key. Whenever the stream is missing, behind or unsure,
`quote()` returns None and the bot asks Kalshi the old way instead.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import deque

from .models import Quote

log = logging.getLogger("kbot.live")

WS_URL = "wss://external-api-ws.kalshi.com/trade-api/ws/v2"
WS_PATH = "/trade-api/ws/v2"
MAX_SILENCE = 2.5  # seconds without any message before the stream isn't trusted
CHECK_EVERY = 60.0  # seconds between comparisons with a normal request


class Gap(Exception):
    """A message was missed, so the book in memory can't be trusted."""


class LiveBook:
    def __init__(self, signer) -> None:
        self._signer = signer
        self.ticker: str | None = None
        self.yes: dict[float, float] = {}
        self.no: dict[float, float] = {}
        self.ready = False
        self.last_msg = 0.0
        self.changed = asyncio.Event()
        self.tops: deque = deque(maxlen=400)  # recent (time, best yes bid, best no bid)
        self.used = self.missed = self.updates = 0
        self._seq: int | None = None
        self._task: asyncio.Task | None = None
        self._ws = None
        self.refused = False

    # ---- the book ----

    def handle(self, raw: str | bytes) -> None:
        d = json.loads(raw)
        kind, msg = d.get("type"), d.get("msg") or {}
        if kind == "error":
            raise RuntimeError(f"Kalshi stream error {msg.get('code')}: {msg.get('msg')}")
        if kind not in ("orderbook_snapshot", "orderbook_delta") or msg.get("market_ticker") != self.ticker:
            return
        seq = d.get("seq")
        if kind == "orderbook_snapshot":
            self.yes = {round(float(p), 4): float(n) for p, n in msg.get("yes_dollars_fp") or []}
            self.no = {round(float(p), 4): float(n) for p, n in msg.get("no_dollars_fp") or []}
            self.ready = True
        else:
            if not self.ready or (self._seq is not None and seq is not None and seq != self._seq + 1):
                raise Gap(f"expected message {None if self._seq is None else self._seq + 1}, got {seq}")
            side = self.yes if msg["side"] == "yes" else self.no
            p = round(float(msg["price_dollars"]), 4)
            n = side.get(p, 0.0) + float(msg["delta_fp"])
            if n > 1e-6:
                side[p] = n
            else:
                side.pop(p, None)
        self._seq = seq
        self.last_msg = time.time()
        self.updates += 1
        top = (max(self.yes, default=None), max(self.no, default=None))
        if not self.tops or self.tops[-1][1:] != top:
            self.tops.append((self.last_msg, *top))
            self.changed.set()

    def peek(self, ticker: str) -> Quote | None:
        """The live quote, or None when it can't be trusted right now."""
        now = time.time()
        if not self.ready or ticker != self.ticker or now - self.last_msg > MAX_SILENCE:
            return None
        yb, nb = max(self.yes, default=None), max(self.no, default=None)
        if yb is not None and nb is not None and yb + nb >= 1.0:  # crossed: mid-update or wrong
            return None
        return Quote(yes_bid=yb, yes_bid_size=self.yes.get(yb, 0.0), no_bid=nb,
                     no_bid_size=self.no.get(nb, 0.0), ts=self.last_msg)

    def quote(self, ticker: str) -> Quote | None:
        q = self.peek(ticker)
        if q is None:
            self.missed += 1
        else:
            self.used += 1
        return q

    def agrees(self, q: Quote, since: float) -> bool:
        """Was `q` (from a normal request) the top of the live book at any time since `since`?"""
        before = [t for t in self.tops if t[0] <= since][-1:]
        return any((yb, nb) == (q.yes_bid, q.no_bid) for _, yb, nb in before + [t for t in self.tops if t[0] > since])

    # ---- the connection ----

    def follow(self, ticker: str) -> None:
        """Switch to `ticker` (a new 15-minute window)."""
        if ticker == self.ticker or self.refused:
            return
        if self.ticker and self.used + self.missed:
            log.info("live prices used for %d of %d checks in %s (%d updates)",
                     self.used, self.used + self.missed, self.ticker, self.updates)
        if self._task:
            self._task.cancel()
        self._reset()
        self.ticker, self.used, self.missed, self.updates = ticker, 0, 0, 0
        self._task = asyncio.create_task(self._run(ticker))

    def _reset(self) -> None:
        self.ready, self._seq, self.yes, self.no = False, None, {}, {}
        self.tops.clear()

    def restart(self, why: str) -> None:
        """Drop this connection; the loop opens a new one."""
        log.warning("live prices: %s; reconnecting", why)
        self._reset()
        if self._task and self.ticker:
            self._task.cancel()
            self._task = asyncio.create_task(self._run(self.ticker, 1.0))

    async def close(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass

    async def _run(self, ticker: str, wait: float = 0.0) -> None:
        import websockets

        key = "additional_headers" if int(websockets.__version__.split(".")[0]) >= 14 else "extra_headers"
        backoff = 1.0
        await asyncio.sleep(wait)
        while True:
            try:
                headers = self._signer.headers("GET", WS_PATH)
                async with websockets.connect(WS_URL, ping_interval=10, ping_timeout=10, max_size=2**22,
                                              **{key: headers}) as ws:
                    await ws.send(json.dumps({"id": 1, "cmd": "subscribe", "params": {
                        "channels": ["orderbook_delta"], "market_ticker": ticker}}))
                    async for raw in ws:
                        first = not self.ready
                        self.handle(raw)
                        if first and self.ready:
                            backoff = 1.0
                            log.info("live prices connected for %s", ticker)
                raise ConnectionError("closed by Kalshi")
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self._reset()
                text = f"{type(e).__name__}: {e}"[:160]
                if "401" in text or "403" in text:
                    self.refused = True
                    log.warning("Kalshi refused the live price stream (%s); using normal requests", text)
                    return
                log.warning("live prices dropped (%s); reconnecting in %.0fs", text, backoff)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 30.0)
