"""Buy/sell decisions: trade when Kalshi's price is far enough from fair value
to pay the taker fee and leave a safety margin."""

from __future__ import annotations

import math
from dataclasses import dataclass

from .config import StrategyConfig
from .fees import taker_fee_per_contract
from .models import OrderIntent, Position, Quote


@dataclass(frozen=True)
class Edges:
    yes: float | None  # fair P(yes) - yes ask - fee
    no: float | None  # fair P(no) - no ask - fee


def entry_edges(p_yes: float, q: Quote) -> Edges:
    ey = en = None
    if q.yes_ask is not None:
        ey = p_yes - q.yes_ask - taker_fee_per_contract(q.yes_ask)
    if q.no_ask is not None:
        en = (1.0 - p_yes) - q.no_ask - taker_fee_per_contract(q.no_ask)
    return Edges(ey, en)


def whole_contracts(dollars: float, price: float) -> int:
    """How many whole contracts `dollars` buys. (`25 // 0.2` gives 124: float division drops one.)"""
    return max(0, int(math.floor(dollars / price + 1e-9))) if price > 0 else 0


def size_for(price: float, book_size: float, pos: Position, max_contracts: int, max_dollars: float) -> int:
    room_contracts = max_contracts - pos.contracts_bought
    room_dollars = max_dollars - pos.dollars_spent
    n = min(book_size, room_contracts, room_dollars / price if price > 0 else 0)
    return max(0, int(math.floor(n + 1e-9)))


def decide(
    p_yes: float,
    q: Quote,
    pos: Position,
    secs_left: float,
    secs_since_open: float,
    cfg: StrategyConfig,
    max_contracts: int,
    max_dollars: float,
) -> OrderIntent | None:
    """Return at most one order for this tick, or None."""
    # Early exit first: if the market will pay more than our fair value.
    if cfg.allow_early_exit and pos.count > 0 and secs_left > 2:
        if pos.outcome == "yes" and q.yes_bid is not None:
            gain = q.yes_bid - taker_fee_per_contract(q.yes_bid) - p_yes
            if gain >= cfg.exit_edge and q.yes_bid_size > 0:
                n = int(min(pos.count, q.yes_bid_size))
                if n > 0:
                    return OrderIntent(pos.ticker, "yes", "sell", n, q.yes_bid, f"exit gain {gain:.3f}")
        if pos.outcome == "no" and q.no_bid is not None:
            gain = q.no_bid - taker_fee_per_contract(q.no_bid) - (1.0 - p_yes)
            if gain >= cfg.exit_edge and q.no_bid_size > 0:
                n = int(min(pos.count, q.no_bid_size))
                if n > 0:
                    return OrderIntent(pos.ticker, "no", "sell", n, q.no_bid, f"exit gain {gain:.3f}")

    if secs_since_open < cfg.skip_first_secs or secs_left < cfg.skip_last_secs:
        return None

    e = entry_edges(p_yes, q)
    candidates: list[tuple[float, str, float, float]] = []
    if e.yes is not None and q.yes_ask is not None and pos.outcome in (None, "yes"):
        candidates.append((e.yes, "yes", q.yes_ask, q.yes_ask_size))
    if e.no is not None and q.no_ask is not None and pos.outcome in (None, "no"):
        candidates.append((e.no, "no", q.no_ask, q.no_ask_size))
    if not candidates:
        return None

    edge, outcome, ask, ask_size = max(candidates)
    if edge < cfg.min_edge or not (cfg.min_price <= ask <= cfg.max_price):
        return None
    if edge > cfg.max_edge:
        # A tight, deep book rarely misprices by this much; far more often our
        # spot price is stale or the model is wrong. Skip rather than trust it.
        return None
    n = size_for(ask, ask_size, pos, max_contracts, max_dollars)
    if n <= 0:
        return None
    return OrderIntent(pos.ticker, outcome, "buy", n, ask, f"edge {edge:.3f}")


def vol_ratio(closes_15m: list[float]) -> float | None:
    """Recent (6 h) 15-minute volatility over the longer (~2 day) average."""
    r = [math.log(b / a) for a, b in zip(closes_15m[:-1], closes_15m[1:])]
    if len(r) < 150:
        return None
    s_recent = math.sqrt(sum(x * x for x in r[-24:]) / 24)
    s_long = math.sqrt(sum(x * x for x in r) / len(r))
    return s_recent / s_long if s_long > 0 else None


def move_sizes(closes_15m: list[float]) -> tuple[float, float] | None:
    """(last window, last hour) moves in recent standard deviations, computed
    exactly as reversal_side does, so other thresholds can be replayed later."""
    if len(closes_15m) < 26:
        return None
    r = [math.log(b / a) for a, b in zip(closes_15m[:-1], closes_15m[1:])]
    sd = math.sqrt(sum(x * x for x in r[-24:]) / 24)
    if sd <= 0:
        return None
    return r[-1] / sd, sum(r[-4:]) / (sd * 2)


def reversal_side(closes_15m: list[float], z_threshold: float = 2.0,
                  max_vol_ratio: float = 0.0, usd_threshold: float = 0.0) -> str | None:
    """Mean reversion after a big move (see kbot.research).

    `closes_15m`: completed 15-minute closes, oldest first, ending at the
    current window's open. If the last window or the last hour moved more
    than `z_threshold` standard deviations of recent 15-minute moves, bet on a
    reversal: "yes" (up) after a drop, "no" (down) after a rally.

    If `max_vol_ratio` > 0, skip when recent volatility is more than that
    multiple of the ~2-day average: in high-volatility stretches big moves
    tended to keep going (about 50% reversal in backtest, vs ~55% otherwise).

    If `usd_threshold` > 0 (Explorer Quick), fixed dollar moves replace the
    std-dev test: the last window moved at least `usd_threshold` dollars, or the
    last hour at least twice that. Same order as the std-dev test.
    """
    if len(closes_15m) < 26:
        return None
    if max_vol_ratio > 0:
        vr = vol_ratio(closes_15m)
        if vr is not None and vr > max_vol_ratio:
            return None
    if usd_threshold > 0:
        d15 = closes_15m[-1] - closes_15m[-2]
        d60 = closes_15m[-1] - closes_15m[-5]
        u = usd_threshold * (1 - 1e-9)  # so a move of exactly the threshold counts despite float rounding
        if d15 <= -u or d60 <= -2 * u:
            return "yes"
        if d15 >= u or d60 >= 2 * u:
            return "no"
        return None
    r = [math.log(b / a) for a, b in zip(closes_15m[:-1], closes_15m[1:])]
    sd = math.sqrt(sum(x * x for x in r[-24:]) / 24)
    if sd <= 0:
        return None
    z15 = r[-1] / sd
    z60 = sum(r[-4:]) / (sd * 2)
    if z15 < -z_threshold or z60 < -z_threshold:
        return "yes"
    if z15 > z_threshold or z60 > z_threshold:
        return "no"
    return None


def decide_trend(
    prev_result: str | None,
    q: Quote,
    pos: Position,
    secs_since_open: float,
    secs_left: float,
    cfg: StrategyConfig,
    max_contracts: int,
    max_dollars: float,
    reason: str | None = None,
) -> OrderIntent | None:
    """Buy `prev_result`'s side once at the open and hold to settlement.

    Used by trend mode (the side the previous window settled on) and
    reversal mode (the side opposite a big move).

    One entry per window, early in the window, held to settlement.
    """
    if prev_result not in ("yes", "no") or pos.trades > 0:
        return None
    if secs_since_open > cfg.trend_entry_secs or secs_left < cfg.skip_last_secs:
        return None
    ask = q.yes_ask if prev_result == "yes" else q.no_ask
    size = q.yes_ask_size if prev_result == "yes" else q.no_ask_size
    if ask is None or not (cfg.min_price <= ask <= cfg.max_price):
        return None
    # A maker bid rests at our bid; the size shown at the ask is someone else's
    # order and must not shrink the bet. Taker orders still cannot exceed it.
    shown = float(max_contracts) if cfg.entry == "maker" else size
    n = size_for(ask, shown, pos, max_contracts, max_dollars)
    if n <= 0:
        return None
    return OrderIntent(pos.ticker, prev_result, "buy", n, ask, reason or f"trend: last window {prev_result}")


def maker_bid(outcome: str, q: Quote) -> float | None:
    """Price to rest at: join the current best bid on our side."""
    return q.yes_bid if outcome == "yes" else q.no_bid


def maker_filled(outcome: str, limit: float, q: Quote) -> bool:
    """Conservative paper fill rule for a resting bid at `limit`.

    Count it filled only when the ask on our side has come down to our price
    or lower, i.e. sellers reached our level. Merely sitting at the best bid
    is not enough, because others ahead of us in the queue fill first.
    """
    ask = q.yes_ask if outcome == "yes" else q.no_ask
    return ask is not None and ask <= limit + 1e-9
