"""Swing mode: fade a sharp BTC move inside the window, then cash out early.

Several trades are allowed per window, one open at a time, each up to
`trade_dollars` and `trade_contracts`. The window-wide risk caps still apply.

Entry: after a down swing that has started to turn back up,
buy YES (up). After an up swing that has started to turn back down, buy NO (down).

With SWING_FOLLOW=1 (the follow bot) the same signal is traded the other way:
it bets the swing carries on, so NO after a drop and YES after a rise.

Exit:
  * Up `take_profit` (75%) or more after fees: sell, unless BTC is still moving
    our way. Then hold for more, with 75% as the stop: sell as soon as the gain
    falls back to that line.
  * Last `exit_secs` seconds: sell whatever is left, except a bet that is on
    track to win (bid at `hold_bid` or higher and the model agrees), which is
    held to settlement. Losing bets are never held to the result.
  * From `loser_exit_secs` (120) seconds left: sell a trade that is losing
    after fees, unless it is on track to win as above. Winners ride on.
"""
from __future__ import annotations

import logging
import math
import os
from collections import deque
from dataclasses import dataclass, field

from .fees import taker_fee_per_contract
from .models import OrderIntent, Position, Quote
from .signal import size_for

log = logging.getLogger("kbot.swing")


@dataclass
class SwingConfig:
    lookback: int = 90  # seconds over which a swing is measured
    z: float = 1.5  # swing size, in standard deviations of recent moves
    turn_secs: int = 10  # BTC must have turned back over this many seconds
    momentum_secs: int = 20  # "still moving our way" is judged over this
    take_profit: float = 0.75  # gain on money paid, after both fees; also the stop once passed
    min_price: float = 0.15
    max_price: float = 0.55  # above ~0.55 a 75% gain is out of reach
    stop_loss: float = 0.0  # sell at this loss on money paid (0 = off, tested: no help)
    entry_min_left: int = 240  # no new swing with less than this left
    exit_secs: int = 60
    loser_exit_secs: int = 120  # from here, sell a trade that is losing after fees
    trade_dollars: float = 25.0
    trade_contracts: int = 170  # high enough that the dollar cap is what binds
    cooldown_secs: int = 30  # wait after a sale before the next buy
    hold_bid: float = 0.85
    hold_down: float = 0.50
    follow: bool = field(default_factory=lambda: os.environ.get("SWING_FOLLOW") == "1")


@dataclass
class SwingState:
    """BTC prices for the last few minutes, plus whether the open trade is past its target."""
    prices: deque = field(default_factory=lambda: deque(maxlen=600))
    riding: bool = False
    last_open: float = -1e18  # last tick on which a trade was open
    last_no_bid_log: float = -1e18

    def add(self, ts: float, price: float) -> None:
        if not self.prices or ts > self.prices[-1][0]:
            self.prices.append((ts, price))

    def new_window(self) -> None:
        self.riding = False

    def move(self, secs: float) -> float | None:
        """Log price change over the last `secs`, or None without the data."""
        if not self.prices:
            return None
        now, last = self.prices[-1]
        for ts, p in reversed(self.prices):
            if now - ts >= secs:
                return math.log(last / p) if now - ts <= secs * 1.5 + 5 else None
        return None


def swing_side(st: SwingState, sigma: float, cfg: SwingConfig) -> str | None:
    """'yes' after a down swing that is turning up, 'no' after the reverse."""
    turn = st.move(cfg.turn_secs)
    whole = st.move(cfg.lookback)
    if turn is None or whole is None or sigma <= 0:
        return None
    swing = (whole - turn) / (sigma * math.sqrt(cfg.lookback - cfg.turn_secs))
    if swing <= -cfg.z and turn > 0:
        return "yes"
    if swing >= cfg.z and turn < 0:
        return "no"
    return None


def decide_swing(st: SwingState, sigma: float, p_yes: float, q: Quote, pos: Position,
                 secs_left: float, cfg: SwingConfig, max_contracts: int,
                 max_dollars: float) -> OrderIntent | None:
    now = st.prices[-1][0] if st.prices else 0.0
    if pos.count > 0:
        st.last_open = now
        return _exit(st, p_yes, q, pos, secs_left, cfg)
    st.new_window()  # nothing open, so forget the last trade
    if secs_left < cfg.entry_min_left or now - st.last_open < cfg.cooldown_secs:
        return None
    side = swing_side(st, sigma, cfg)
    if side is None:
        return None
    after = "drop" if side == "yes" else "rise"
    if cfg.follow:
        # As tested: only near a coin flip, when the other side is also at or below max_price.
        # Without this limit the idea lost in replay on both old and new windows.
        other = q.yes_ask if side == "yes" else q.no_ask
        if other is None or not cfg.min_price <= other <= cfg.max_price:
            return None
        side = "no" if side == "yes" else "yes"
    ask, size = (q.yes_ask, q.yes_ask_size) if side == "yes" else (q.no_ask, q.no_ask_size)
    if ask is None or not cfg.min_price <= ask <= cfg.max_price:
        return None
    n = min(size_for(ask, size, pos, max_contracts, max_dollars),
            cfg.trade_contracts, int(cfg.trade_dollars / ask + 1e-9))
    if n <= 0:
        return None
    return OrderIntent(pos.ticker, side, "buy", n, ask,
                       ("follow" if cfg.follow else "swing") + ": bought after a " + after)


def _exit(st: SwingState, p_yes: float, q: Quote, pos: Position, secs_left: float,
          cfg: SwingConfig) -> OrderIntent | None:
    yes = pos.outcome == "yes"
    bid, size = (q.yes_bid, q.yes_bid_size) if yes else (q.no_bid, q.no_bid_size)
    if bid is None or bid <= 0 or size < 1 or secs_left < 2:
        now = st.prices[-1][0] if st.prices else 0.0
        if secs_left <= max(cfg.exit_secs, cfg.loser_exit_secs) and now - st.last_no_bid_log >= 10:
            st.last_no_bid_log = now  # the next tick tries again
            log.info("swing: no bid to sell %s %s into, %.0fs left, retrying", pos.outcome, pos.ticker, secs_left)
        return None
    n = int(min(pos.count, size))
    fair = p_yes if yes else 1.0 - p_yes
    paid = pos.avg_price + taker_fee_per_contract(pos.avg_price)
    gain = (bid - taker_fee_per_contract(bid)) / paid - 1.0

    def sell(why: str) -> OrderIntent:
        return OrderIntent(pos.ticker, pos.outcome, "sell", n, bid, f"{'follow' if cfg.follow else 'swing'}: {why} ({gain:+.0%})")

    if secs_left <= cfg.exit_secs:
        if bid >= cfg.hold_bid and fair >= bid:
            return None  # large plus and the model agrees: hold, it is on track to win
        # Losing trades are never held to the result (owner's rule, 2026-12-22): sell.
        return sell("time to get out")
    if secs_left <= cfg.loser_exit_secs and gain < 0 and not (bid >= cfg.hold_bid and fair >= bid):
        # A losing trade is sold early, while there are still buyers; winners ride on.
        return sell("losing near the close")

    if cfg.stop_loss > 0 and gain <= -cfg.stop_loss:
        return sell("stop loss")
    if st.riding:
        return sell("fell back to the stop") if gain <= cfg.take_profit else None
    if gain >= cfg.take_profit:
        m = st.move(cfg.momentum_secs)
        if m is not None and (m > 0 if yes else m < 0):
            st.riding = True  # still going our way: hold, with the target as the stop
            return None
        return sell("took profit")
    return None
