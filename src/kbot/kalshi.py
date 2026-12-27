"""Kalshi REST client: public market data plus signed order calls."""

from __future__ import annotations

import base64
import logging
import time
from datetime import datetime
from urllib.parse import urlparse

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ed25519, padding, rsa

from .models import Market, Quote

log = logging.getLogger("kbot.kalshi")


def parse_time(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def _f(x) -> float | None:
    return None if x in (None, "") else float(x)


class Signer:
    """Builds Kalshi auth headers. Signs timestamp_ms + METHOD + path (no query)."""

    def __init__(self, key_id: str, private_key_pem: bytes) -> None:
        self.key_id = key_id
        self.key = serialization.load_pem_private_key(private_key_pem, password=None)
        if not isinstance(self.key, (rsa.RSAPrivateKey, ed25519.Ed25519PrivateKey)):
            raise ValueError("Kalshi keys must be RSA or Ed25519")

    @classmethod
    def from_file(cls, key_id: str, path: str) -> "Signer":
        with open(path, "rb") as fh:
            return cls(key_id, fh.read())

    def sign(self, message: bytes) -> bytes:
        if isinstance(self.key, ed25519.Ed25519PrivateKey):
            return self.key.sign(message)
        return self.key.sign(
            message,
            padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH),
            hashes.SHA256(),
        )

    def headers(self, method: str, path: str, ts_ms: int | None = None) -> dict[str, str]:
        ts = str(ts_ms if ts_ms is not None else int(time.time() * 1000))
        path_only = path.split("?", 1)[0]
        sig = self.sign((ts + method.upper() + path_only).encode())
        return {
            "KALSHI-ACCESS-KEY": self.key_id,
            "KALSHI-ACCESS-TIMESTAMP": ts,
            "KALSHI-ACCESS-SIGNATURE": base64.b64encode(sig).decode(),
        }


def window_ticker(series: str, close_utc: datetime) -> str:
    """Ticker for the window closing at `close_utc`, e.g. KXBTC15M-26DEC201730-30.

    Kalshi names KXBTC15M markets by their close time in US Eastern time.
    """
    from zoneinfo import ZoneInfo

    et = close_utc.astimezone(ZoneInfo("America/New_York"))
    return f"{series}-{et:%y}{et:%b}".upper() + f"{et:%d%H%M}-{et:%M}"


def next_close(now_ts: float) -> datetime:
    """The next quarter-hour boundary after `now_ts` (UTC)."""
    from datetime import timezone

    q = (int(now_ts) // 900 + 1) * 900
    return datetime.fromtimestamp(q, timezone.utc)


def price_tick(price: float) -> float:
    """KXBTC15M ticks: 1 cent between 0.10 and 0.90, 0.1 cent outside."""
    return 0.01 if 0.10 <= price <= 0.90 else 0.001


def snap_price(price: float, up: bool) -> float:
    """Round a limit price onto the tick grid (up for buys, down for sells)."""
    import math

    tick = price_tick(price)
    steps = price / tick
    steps = math.ceil(steps - 1e-9) if up else math.floor(steps + 1e-9)
    return round(min(max(steps * tick, 0.001), 0.999), 4)


class KalshiClient:
    def __init__(self, base_url: str, signer: Signer | None = None, timeout: float = 5.0,
                 read_auth: httpx.Auth | None = None) -> None:
        self.base = base_url.rstrip("/")
        self.base_path = urlparse(self.base).path  # e.g. /trade-api/v2
        self.signer = signer
        self.http = httpx.AsyncClient(timeout=timeout, headers={"User-Agent": "kbot/0.1"}, auth=read_auth)

    async def close(self) -> None:
        await self.http.aclose()

    async def _req(self, method: str, path: str, *, auth: bool = False, **kw) -> dict:
        headers = {}
        if auth:
            if not self.signer:
                raise RuntimeError("this call needs an API key")
            headers = self.signer.headers(method, self.base_path + path)
        for attempt in range(4):
            r = await self.http.request(method, self.base + path, headers=headers, **kw)
            if r.status_code == 429:
                log.warning("kalshi rate limit (429) on %s %s, attempt %d", method, path, attempt + 1)
                await _sleep(0.25 * 2**attempt)
                if auth:
                    headers = self.signer.headers(method, self.base_path + path)
                continue
            if r.status_code >= 400:
                raise httpx.HTTPStatusError(f"{method} {path} -> {r.status_code}: {r.text[:300]}", request=r.request, response=r)
            return r.json() if r.content else {}
        raise RuntimeError(f"{method} {path}: rate limited")

    # ---- public market data ----

    async def open_markets(self, series: str) -> list[Market]:
        data = await self._req("GET", "/markets", params={"series_ticker": series, "status": "open", "limit": 50})
        return [market_from_json(m) for m in data.get("markets", [])]

    async def previous_ticker(self, series: str, open_time: datetime) -> str | None:
        """Ticker of the window that closed when `open_time`'s window opened."""
        ts = int(open_time.timestamp())
        data = await self._req(
            "GET", "/markets",
            params={"series_ticker": series, "min_close_ts": ts - 60, "max_close_ts": ts + 60, "limit": 5},
        )
        for m in data.get("markets", []):
            if abs(parse_time(m["close_time"]).timestamp() - ts) < 1:
                return m["ticker"]
        return None

    async def trades(self, ticker: str, min_ts: int, max_ts: int, max_pages: int = 3) -> list[dict]:
        """Public trades in one market (newest first), up to max_pages x 1000."""
        out: list[dict] = []
        cursor = None
        for _ in range(max_pages):
            params = {"ticker": ticker, "min_ts": min_ts, "max_ts": max_ts, "limit": 1000}
            if cursor:
                params["cursor"] = cursor
            data = await self._req("GET", "/markets/trades", params=params)
            out.extend(data.get("trades", []))
            cursor = data.get("cursor")
            if not cursor:
                break
        return out

    async def market(self, ticker: str) -> dict:
        return (await self._req("GET", f"/markets/{ticker}")).get("market", {})

    async def current_market(self, series: str, now_ts: float) -> Market | None:
        """Read the current window directly by ticker. Single-market reads are
        fresher than filtered listings, which can lag at window rollover."""
        try:
            m = await self.market(window_ticker(series, next_close(now_ts)))
        except httpx.HTTPStatusError:
            return None
        if not m or m.get("status") != "active":
            return None
        mk = market_from_json(m)
        return mk if mk.open_time.timestamp() <= now_ts < mk.close_time.timestamp() else None

    async def orderbook(self, ticker: str) -> Quote:
        data = await self._req("GET", f"/markets/{ticker}/orderbook", params={"depth": 5})
        return quote_from_orderbook(data, time.time())

    # ---- signed calls ----

    async def balance(self) -> dict:
        return await self._req("GET", "/portfolio/balance", auth=True)

    async def create_order(self, body: dict) -> dict:
        return await self._req("POST", "/portfolio/events/orders", auth=True, json=body)

    async def cancel_order(self, order_id: str) -> dict:
        return await self._req("DELETE", f"/portfolio/events/orders/{order_id}", auth=True)


async def _sleep(s: float) -> None:
    import asyncio

    await asyncio.sleep(s)


def market_from_json(m: dict) -> Market:
    return Market(
        ticker=m["ticker"],
        open_time=parse_time(m["open_time"]),
        close_time=parse_time(m["close_time"]),
        strike=_f(m.get("floor_strike")),
        status=m.get("status", ""),
    )


def quote_from_orderbook(data: dict, ts: float) -> Quote:
    """orderbook_fp: {yes_dollars: [[price, size], ...], no_dollars: [...]},
    levels sorted ascending, so the best bid is the last element."""
    ob = data.get("orderbook_fp") or {}
    yes = ob.get("yes_dollars") or []
    no = ob.get("no_dollars") or []
    yb, ys = (float(yes[-1][0]), float(yes[-1][1])) if yes else (None, 0.0)
    nb, ns = (float(no[-1][0]), float(no[-1][1])) if no else (None, 0.0)
    return Quote(yes_bid=yb, yes_bid_size=ys, no_bid=nb, no_bid_size=ns, ts=ts)
