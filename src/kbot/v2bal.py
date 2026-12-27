"""Crypto Quick v2: the Crypto Quick rules (kbot.multi's Bot) on six coins, betting only from a paper balance.

The balance starts at V2_BALANCE ($250) at the start time saved in v2_balance.json and is shared by all coins:

    balance   = start + P&L of bets placed since the start
    available = balance - cost of open bets placed since the start - cost of waiting bids

Each bet is sized as in Crypto Quick (up to about $25), cut to the whole contracts `available` can pay for. If
not even one contract fits, there is no bid (logged "balance") and the coin may try again later in the same entry
window. Wins add, losses take away, nothing resets at midnight and there is no top-up. The balance is rebuilt from
the coins' databases and the saved start, so a restart gives the same number. Open bets are reloaded and
settled when Kalshi has a result, so a restart cannot spend that money twice or leave it open forever. Paper only.

    python -m kbot.v2bal     (run.bat / run.sh set the settings)
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import signal as os_signal
import sqlite3
import time
from pathlib import Path

from . import config as config_mod
from .bot import Bot
from .fees import taker_fee
from .models import OrderIntent
from .multi import coin_config, parse_coins
from .signal import maker_bid, whole_contracts

log = logging.getLogger("kbot.v2bal")

STATE = "v2_balance.json"


def load_start(path: str = STATE, amount: float = 250.0, now: float | None = None) -> tuple[float, float]:
    """(start_ts, start_amount), saved on first use and never reset afterwards."""
    p = Path(path)
    if p.exists():
        d = json.loads(p.read_text())
        return float(d["start_ts"]), float(d["start_balance"])
    start = time.time() if now is None else now
    payload = json.dumps({"start_ts": start, "start_balance": amount,
                          "note": "Crypto Quick v2 paper balance; delete nothing here, it is the start of the count"})
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(payload)
    os.replace(tmp, p)
    return start, amount


class Wallet:
    """One balance for all coins, recomputed from their databases plus the bids now waiting."""

    def __init__(self, start_ts: float, start_amount: float) -> None:
        self.start_ts, self.start_amount = start_ts, start_amount
        self.bots: list[Bot] = []

    def _db_sums(self) -> tuple[float, float]:
        pnl = open_cost = 0.0
        for b in self.bots:
            db: sqlite3.Connection = b.ledger.db
            new = "SELECT ticker FROM fills WHERE action='buy' GROUP BY ticker HAVING MIN(ts) >= ?"
            pnl += db.execute(f"SELECT COALESCE(SUM(pnl),0) FROM settlements WHERE ticker IN ({new})",
                              (self.start_ts,)).fetchone()[0]
            open_cost += db.execute(
                f"SELECT COALESCE(SUM(count*price + fee),0) FROM fills WHERE action='buy' AND ticker IN ({new}) "
                "AND ticker NOT IN (SELECT ticker FROM settlements)", (self.start_ts,)).fetchone()[0]
        return pnl, open_cost

    def waiting(self) -> float:
        return sum(b.resting[0].count * b.resting[0].price for b in self.bots if b.resting)

    def balance(self) -> float:
        return self.start_amount + self._db_sums()[0]

    def available(self) -> float:
        pnl, open_cost = self._db_sums()
        return self.start_amount + pnl - open_cost - self.waiting()

    def describe(self) -> str:
        pnl, open_cost = self._db_sums()
        w = self.waiting()
        return (f"balance ${self.start_amount + pnl:.2f}, available ${self.start_amount + pnl - open_cost - w:.2f} "
                f"(open ${open_cost:.2f}, waiting ${w:.2f})")


class BalanceBot(Bot):
    """Crypto Quick's Bot; the only change is that a new bet is cut to what the shared balance can pay for."""

    def __init__(self, cfg, wallet: Wallet) -> None:
        super().__init__(cfg)
        self.wallet = wallet
        wallet.bots.append(self)

    async def _act(self, intent, quote, pos, fair_p, secs_left, now) -> None:
        # Same conditions under which Bot._act would bet (nothing in it really waits before the bid or fill is
        # recorded, so two coins can never spend the same money).
        one_shot = self.cfg.strategy.mode in ("trend", "reversal")
        if intent is not None and intent.action == "buy" and not (one_shot and (self.entry_done or self.resting)):
            maker = one_shot and self.cfg.strategy.entry == "maker"
            limit = maker_bid(intent.outcome, quote) if maker else intent.price
            if limit and limit > 0:
                avail = self.wallet.available()
                afford = whole_contracts(avail, limit)
                if not maker:  # buying at the ask also costs a fee
                    afford = min(afford, intent.count)
                    while afford > 0 and afford * limit + taker_fee(limit, afford) > avail + 1e-9:
                        afford -= 1
                if afford < 1:
                    if getattr(self, "_balance_logged", None) != intent.ticker:
                        self._balance_logged = intent.ticker
                        log.info("%sbalance: no bid for %s %s @ %.2f, only $%.2f available", self.tag,
                                 intent.ticker, intent.outcome, limit, avail)
                        self.ledger.event("info", f"balance: no bid {intent.ticker} {intent.outcome} @ {limit:.2f}, "
                                                  f"available {avail:.2f}")
                    # Bot._act would also check a fill on an old bid first; there is none (not self.resting).
                    return
                want = min(intent.count, whole_contracts(self.cfg.risk.max_dollars_per_window, limit))
                if afford < want:
                    log.info("%sbalance: bid for %s cut from %d to %d contracts, $%.2f available", self.tag,
                             intent.ticker, want, afford, avail)
                    self.ledger.event("info", f"balance: {intent.ticker} cut {want} -> {afford}, available {avail:.2f}")
                    intent = OrderIntent(intent.ticker, intent.outcome, intent.action, afford, intent.price, intent.reason)
        await super()._act(intent, quote, pos, fair_p, secs_left, now)

    async def check_settlements(self, now: float) -> None:
        before = len(self.pending_settle)
        await super().check_settlements(now)
        if len(self.pending_settle) < before:
            log.info("%sv2 %s", self.tag, self.wallet.describe())


def build(base: config_mod.Config, coins: list[tuple[str, float]], wallet: Wallet) -> list[Bot]:
    if base.mode != "paper":
        raise SystemExit("kbot.v2bal runs in paper mode only")
    bots = []
    for coin, usd in coins:
        b = BalanceBot(coin_config(base, coin, usd), wallet)
        b.tag = f"{coin} "
        bots.append(b)
    return bots


async def amain() -> None:
    base = config_mod.from_env()
    coins = parse_coins(os.environ.get("COINS", ""))
    start_ts, amount = load_start(STATE, float(os.environ.get("V2_BALANCE", "250")))
    wallet = Wallet(start_ts, amount)
    bots = build(base, coins, wallet)
    log.info("crypto quick v2 (PAPER): Crypto Quick's rules on %d coins (%s), betting only from a shared balance "
             "that started at $%.2f on %s; %s. Records %s", len(bots),
             ", ".join(f"{c}" + (f" ${u:g}" if u else "") for c, u in coins), amount,
             time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(start_ts)), wallet.describe(),
             ", ".join(b.cfg.db_path for b in bots))

    loop, signals = asyncio.get_running_loop(), (os_signal.SIGINT, os_signal.SIGTERM)

    def stop() -> None:
        log.info("stopping; open bets are saved and settle after the next start")
        for b in bots:
            b.stop()
        for s in signals:  # a second Ctrl+C stops at once
            loop.remove_signal_handler(s)

    for s in signals:
        try:
            loop.add_signal_handler(s, stop)
        except NotImplementedError:  # Windows: main() catches Ctrl+C instead
            pass

    async def one(i: int, b: Bot) -> None:
        await asyncio.sleep(i * 0.13)  # stagger the coins' requests
        try:
            await b.run()
        except Exception as ex:  # say so now, not when every other coin has finished too
            log.error("%sstopped by an error; the other coins carry on. Restart the bot to bring it back.",
                      b.tag, exc_info=ex)
        finally:
            await b.close()

    await asyncio.gather(*(one(i, b) for i, b in enumerate(bots)), return_exceptions=True)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    try:
        asyncio.run(amain())
    except KeyboardInterrupt:
        log.info("stopped")


if __name__ == "__main__":
    main()
