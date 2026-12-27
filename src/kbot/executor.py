"""Turn an OrderIntent into a Fill.

PaperExecutor simulates a fill at the quoted price, capped by the size shown
on the book. KalshiExecutor sends an immediate-or-cancel limit order to the
demo or live exchange through Create Order V2.
"""

from __future__ import annotations

import uuid

from .fees import taker_fee
from .kalshi import KalshiClient, snap_price
from .models import Fill, OrderIntent, Quote


class PaperExecutor:
    mode = "paper"

    async def execute(self, intent: OrderIntent, q: Quote) -> Fill:
        if intent.outcome == "yes":
            avail = q.yes_ask_size if intent.action == "buy" else q.yes_bid_size
        else:
            avail = q.no_ask_size if intent.action == "buy" else q.no_bid_size
        n = float(min(intent.count, int(avail)))
        return Fill(
            ticker=intent.ticker,
            outcome=intent.outcome,
            action=intent.action,
            count=n,
            price=intent.price,
            fee=taker_fee(intent.price, n),
            order_id=f"paper-{uuid.uuid4().hex[:10]}",
        )


def to_v2_order(intent: OrderIntent) -> dict:
    """Map buy/sell YES/NO onto V2's single YES-price book.

    bid = buy YES (or close a NO), ask = sell YES (or open/hold NO).
    A NO price q is the YES price 1 - q on the same book.
    """
    if intent.outcome == "yes":
        side = "bid" if intent.action == "buy" else "ask"
        yes_price = intent.price
    else:
        side = "ask" if intent.action == "buy" else "bid"
        yes_price = 1.0 - intent.price
    # Quoted prices are already on the tick grid; snapping only removes float
    # noise. A bid rounds up and an ask rounds down so the IOC still crosses.
    price = snap_price(yes_price, up=(side == "bid"))
    body = {
        "ticker": intent.ticker,
        "side": side,
        "count": str(int(intent.count)),
        "price": f"{price:.4f}",
        "time_in_force": "immediate_or_cancel",
        "self_trade_prevention_type": "taker_at_cross",
        "client_order_id": f"kbot-{uuid.uuid4().hex[:20]}",
    }
    if intent.action == "sell":
        body["reduce_only"] = True
    return body


class KalshiExecutor:
    def __init__(self, client: KalshiClient, mode: str) -> None:
        assert mode in ("demo", "live")
        self.client = client
        self.mode = mode

    async def execute(self, intent: OrderIntent, q: Quote) -> Fill:
        body = to_v2_order(intent)
        resp = await self.client.create_order(body)
        filled = float(resp.get("fill_count") or 0)
        avg_yes = resp.get("average_fill_price")
        fee_each = float(resp.get("average_fee_paid") or 0)
        if filled and avg_yes is not None:
            yes_px = float(avg_yes)
            px = yes_px if intent.outcome == "yes" else 1.0 - yes_px
        else:
            px = intent.price
        return Fill(
            ticker=intent.ticker,
            outcome=intent.outcome,
            action=intent.action,
            count=filled,
            price=px,
            fee=fee_each * filled,  # average_fee_paid is per contract
            order_id=resp.get("order_id"),
        )
