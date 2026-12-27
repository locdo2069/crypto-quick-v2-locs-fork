"""Hard limits checked before every order. Any failure blocks the order."""

from __future__ import annotations

import os
import time

from .config import RiskConfig
from .models import OrderIntent, Position


class RiskManager:
    def __init__(self, cfg: RiskConfig) -> None:
        self.cfg = cfg
        self.daily_pnl = 0.0
        self._day = time.strftime("%Y-%m-%d", time.gmtime())

    def roll_day(self, now: float | None = None) -> None:
        day = time.strftime("%Y-%m-%d", time.gmtime(now))
        if day != self._day:
            self._day, self.daily_pnl = day, 0.0

    def record_pnl(self, pnl: float) -> None:
        self.daily_pnl += pnl

    def kill_switch_on(self) -> bool:
        return os.path.exists(self.cfg.kill_file)

    def halted_reason(self) -> str | None:
        if self.kill_switch_on():
            return f"kill switch file '{self.cfg.kill_file}' present"
        if self.daily_pnl <= -self.cfg.max_daily_loss:
            return f"daily loss limit hit ({self.daily_pnl:.2f})"
        return None

    def check(
        self,
        intent: OrderIntent,
        pos: Position,
        btc_age: float,
        book_age: float,
        unsettled_risk: float = 0.0,
    ) -> str | None:
        """Return a reason string if the order must be blocked, else None."""
        if intent.action == "sell":
            # Reducing risk is always allowed unless data is stale.
            if max(btc_age, book_age) > self.cfg.max_data_age_secs:
                return "stale data"
            return None
        reason = self.halted_reason()
        if reason:
            return reason
        if max(btc_age, book_age) > self.cfg.max_data_age_secs:
            return f"stale data (btc {btc_age:.1f}s, book {book_age:.1f}s)"
        if pos.trades >= self.cfg.max_trades_per_window:
            return "max trades per window"
        if pos.contracts_bought + intent.count > self.cfg.max_contracts_per_window:
            return "max contracts per window"
        if pos.dollars_spent + intent.count * intent.price > self.cfg.max_dollars_per_window + 1e-9:
            return "max dollars per window"
        # Worst case: the open position, earlier windows still awaiting their
        # result, and this order all expire worthless. Don't let that take the
        # day past the loss limit.
        worst = unsettled_risk + pos.cost + pos.fees + intent.count * intent.price
        if self.daily_pnl - worst < -self.cfg.max_daily_loss:
            return "order could breach daily loss limit"
        return None
