"""Small data types shared across modules."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime


@dataclass(frozen=True)
class Market:
    ticker: str
    open_time: datetime
    close_time: datetime
    strike: float | None  # floor_strike: settlement average must be >= this
    status: str


@dataclass(frozen=True)
class Quote:
    """Top of book in YES-price terms. Kalshi's book lists bids only:
    a YES ask is 1 - best NO bid, a NO ask is 1 - best YES bid."""

    yes_bid: float | None
    yes_bid_size: float
    no_bid: float | None
    no_bid_size: float
    ts: float

    @property
    def yes_ask(self) -> float | None:
        return None if self.no_bid is None else round(1.0 - self.no_bid, 6)

    @property
    def yes_ask_size(self) -> float:
        return self.no_bid_size

    @property
    def no_ask(self) -> float | None:
        return None if self.yes_bid is None else round(1.0 - self.yes_bid, 6)

    @property
    def no_ask_size(self) -> float:
        return self.yes_bid_size


@dataclass(frozen=True)
class OrderIntent:
    ticker: str
    outcome: str  # "yes" | "no"
    action: str  # "buy" | "sell"
    count: int
    price: float  # limit price for this outcome, in dollars
    reason: str = ""


@dataclass(frozen=True)
class Fill:
    ticker: str
    outcome: str
    action: str
    count: float
    price: float  # average price for this outcome
    fee: float
    order_id: str | None = None


@dataclass
class Position:
    """Position in one window. Only one side is held at a time."""

    ticker: str
    outcome: str | None = None
    count: float = 0.0
    cost: float = 0.0  # dollars paid for the open contracts, fees excluded
    fees: float = 0.0
    realized: float = 0.0  # cash from early sales, net of their cost basis
    trades: int = 0
    history: list[Fill] = field(default_factory=list)

    @property
    def avg_price(self) -> float:
        return self.cost / self.count if self.count else 0.0

    @property
    def dollars_spent(self) -> float:
        """Gross dollars put into this window (for the per-window cap)."""
        return sum(f.count * f.price for f in self.history if f.action == "buy")

    @property
    def contracts_bought(self) -> float:
        return sum(f.count for f in self.history if f.action == "buy")

    def apply(self, fill: Fill) -> None:
        if fill.count <= 0:
            return
        self.history.append(fill)
        self.trades += 1
        self.fees += fill.fee
        if fill.action == "buy":
            if self.outcome not in (None, fill.outcome) and self.count > 0:
                raise ValueError("bot holds one side per window; refusing to hedge")
            self.outcome = fill.outcome
            self.count += fill.count
            self.cost += fill.count * fill.price
        else:
            if fill.outcome != self.outcome or fill.count > self.count + 1e-9:
                raise ValueError("cannot sell more than the open position")
            basis = self.avg_price * fill.count
            self.realized += fill.count * fill.price - basis
            self.cost -= basis
            self.count -= fill.count
            if self.count <= 1e-9:
                self.count, self.cost, self.outcome = 0.0, 0.0, None

    def settle_pnl(self, result: str) -> float:
        """Total window P&L after settlement, net of all fees."""
        payout = self.count if (self.outcome is not None and result == self.outcome) else 0.0
        return self.realized + payout - self.cost - self.fees
