"""Main loop. Run with:  python -m kbot.bot

Every second: poll BTC spot and the current window's order book, update the
fair value, log a signal row, and (if the signal and risk checks agree) trade.
When a window closes, wait for Kalshi's result and book the P&L.
"""

from __future__ import annotations

import asyncio
import dataclasses
import calendar
import logging
import os
import random
import signal as os_signal
import time
from datetime import datetime, timezone

import httpx

from . import config as config_mod
from .config import Config
from .executor import KalshiExecutor, PaperExecutor
from .fair_value import SETTLE_WINDOW_SECS, fair_value
from .feeds import SpotFeed, closes_15m_before
from .kalshi import KalshiClient, Signer, market_from_json
from .keys import read_only_auth
from .ledger import Ledger
from .livebook import CHECK_EVERY, LiveBook
from .models import Fill, Market, OrderIntent, Position
from .risk import RiskManager
from .crowd import flow_from_trades
from .signal import decide, decide_trend, entry_edges, maker_bid, maker_filled, move_sizes, reversal_side, vol_ratio, whole_contracts
from .swing import SwingConfig, SwingState, decide_swing
from .vol import EwmaVol

log = logging.getLogger("kbot")


class Bot:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        signer = Signer.from_file(cfg.key_id, cfg.private_key_path) if cfg.sends_orders else None
        auth = read_only_auth() if cfg.mode == "paper" else None
        self.kalshi = KalshiClient(cfg.rest_base, signer, read_auth=auth)
        # Live prices (paper only, LIVE_PRICES=0 turns them off). Without a key the bot works as before.
        self.live = LiveBook(auth._signer) if auth and os.environ.get("LIVE_PRICES", "1") != "0" else None
        self.last_fair: tuple[str, float] | None = None  # (ticker, fair P(YES)) from the last full tick
        self._live_checked = 0.0
        self._live_wrong = 0
        self.spot = SpotFeed(product=cfg.spot_product)
        self.tag = ""  # coin label in log lines when several coins share a process
        self.vol = EwmaVol()
        self.ledger = Ledger(cfg.db_path)
        self.risk = RiskManager(cfg.risk)
        self.executor = KalshiExecutor(self.kalshi, cfg.mode) if cfg.sends_orders else PaperExecutor()
        self.market: Market | None = None
        self.position: Position | None = None
        self.settle_prints: list[float] = []  # composite prices inside the final minute
        self.pending_settle: list[tuple[Market, Position]] = []
        self.swing, self.swing_cfg = SwingState(), SwingConfig()
        self._stop = asyncio.Event()
        self._last_settle_check = 0.0
        self.prev_ticker: str | None = None
        self.prev_result: str | None = None
        self._last_prev_check = 0.0
        self._last_market_lookup = 0.0
        self.resting: tuple[OrderIntent, float] | None = None  # maker bid + when placed
        self.entry_done = False  # trend/reversal: one entry attempt per window
        self.crowd_done: set[int] = set()  # crowd snapshots taken this window (secs in)
        self._tasks: set[asyncio.Task] = set()
        self._fails, self._fail_kind = 0, None  # ticks failed in a row, and with which error
        self._last_prune = time.time()
        day_start = calendar.timegm(time.strptime(time.strftime("%Y-%m-%d", time.gmtime()), "%Y-%m-%d"))
        self.risk.daily_pnl = self.ledger.pnl_since(day_start, cfg.mode)

    def stop(self) -> None:
        self._stop.set()

    async def close(self) -> None:
        if self.live:
            await self.live.close()
        await self.kalshi.close()
        await self.spot.close()
        self.ledger.commit()

    # ---- window management ----

    async def refresh_market(self, now: float) -> None:
        if self.market and self.market.close_time.timestamp() > now:
            await self._backfill_strike(now)
            return
        if self.market and self.position:
            self.pending_settle.append((self.market, self.position))
        self.market, self.position, self.settle_prints = None, None, []
        self.prev_ticker, self.prev_result = None, None
        if self.resting:
            log.info("maker bid for %s expired at window end", self.resting[0].ticker)
        self.resting, self.entry_done = None, False
        self.swing.new_window()
        # Between windows the next market can take a few seconds to open.
        # Throttle lookups so several bots on one machine don't trip Kalshi's
        # rate limit at each rollover.
        if now - self._last_market_lookup < 1.5:
            return
        self._last_market_lookup = now
        m = await self.kalshi.current_market(self.cfg.series, now)
        if m is None:
            markets = [x for x in await self.kalshi.open_markets(self.cfg.series) if x.close_time.timestamp() > now]
            if not markets:
                return
            m = min(markets, key=lambda x: x.close_time)
        self.market, self.position = m, Position(ticker=m.ticker)
        self._claim_current(m)
        log.info("window %s closes %s target %s", m.ticker, m.close_time.isoformat(), m.strike)

    async def _backfill_strike(self, now: float) -> None:
        """Right at rollover Kalshi can list the market before floor_strike is
        set. Re-read it every few seconds until the target appears."""
        m = self.market
        if m is None or m.strike is not None or now - self._last_market_lookup < 3:
            return
        self._last_market_lookup = now
        try:
            fresh = market_from_json(await self.kalshi.market(m.ticker))
        except Exception as e:
            log.warning("target lookup for %s failed: %s", m.ticker, e)
            return
        if fresh.strike is not None:
            self.market = dataclasses.replace(m, strike=fresh.strike)
            log.info("window %s target %s", m.ticker, fresh.strike)

    def recover_unsettled(self) -> None:
        """Reload paper fills that never received a result.

        A restart used to forget them: the money stayed open forever, and the
        same window could be bought again. They go back on the settle list,
        unless this window is still open, in which case the position is restored.
        """
        if getattr(self, "_recovered", False):
            return
        self._recovered = True
        grouped: dict[str, Position] = {}
        for ticker, outcome, action, count, price, fee in self.ledger.open_fills():
            pos = grouped.setdefault(ticker, Position(ticker=ticker))
            pos.apply(Fill(ticker, outcome, action, float(count), float(price), float(fee or 0.0)))
        now_dt = datetime.now(timezone.utc)
        n = 0
        for ticker, pos in grouped.items():
            if pos.count <= 1e-9:
                continue
            self.pending_settle.append((Market(ticker, now_dt, now_dt, None, "recovered"), pos))
            n += 1
        if n:
            log.info("%srecovering %d unsettled paper bet(s)", self.tag, n)

    def _claim_current(self, m: Market) -> None:
        kept: list[tuple[Market, Position]] = []
        for pm, pp in self.pending_settle:
            if pm.ticker == m.ticker:
                self.position = pp
                if pp.trades:
                    self.entry_done = True
                log.info("%srestored open paper position on %s (%s x%g)", self.tag, m.ticker, pp.outcome, pp.count)
            else:
                kept.append((pm, pp))
        self.pending_settle = kept

    async def check_settlements(self, now: float) -> None:
        if not self.pending_settle or now - self._last_settle_check < 15:
            return
        self._last_settle_check = now
        still: list[tuple[Market, Position]] = []
        for m, pos in self.pending_settle:
            try:
                data = await self.kalshi.market(m.ticker)
            except Exception as e:  # keep trying later
                log.warning("settle lookup %s failed: %s", m.ticker, e)
                still.append((m, pos))
                continue
            result = data.get("result") or ""
            if result not in ("yes", "no"):
                still.append((m, pos))
                continue
            self.ledger.result(m.ticker, result, m.strike, data.get("expiration_value"))
            if pos.trades == 0:
                continue
            pnl = pos.settle_pnl(result)
            self.risk.record_pnl(pnl)
            self.ledger.settlement(self.cfg.mode, m.ticker, result, pos.outcome, pos.count, pnl, pos.fees)
            log.info("settled %s -> %s, pnl %.4f, day %.2f", m.ticker, result, pnl, self.risk.daily_pnl)
        self.pending_settle = still

    async def update_prev_result(self, now: float) -> None:
        """Trend mode: learn how the previous window settled (usually within seconds)."""
        if self.prev_result or not self.market or now - self._last_prev_check < 3:
            return
        self._last_prev_check = now
        try:
            if not self.prev_ticker:
                self.prev_ticker = await self.kalshi.previous_ticker(self.cfg.series, self.market.open_time)
            if self.prev_ticker:
                result = (await self.kalshi.market(self.prev_ticker)).get("result") or ""
                if result in ("yes", "no"):
                    self.prev_result = result
                    log.info("previous window %s settled %s", self.prev_ticker, result.upper())
        except Exception as e:
            log.warning("previous-window lookup failed: %s", e)

    async def update_reversal_side(self, now: float, quote) -> None:
        """Reversal mode: once per window, check for a big move to fade."""
        if self.prev_result is not None or not self.market:
            return
        # After the entry period the answer is only kept for the records, so there is no hurry.
        late = now - self.market.open_time.timestamp() > self.cfg.strategy.trend_entry_secs
        if now - self._last_prev_check < (60 if late else 3):
            return
        self._last_prev_check = now
        try:
            closes = await closes_15m_before(self.spot.http, self.market.open_time.timestamp(), count=200,
                                             product=self.cfg.spot_product)
        except Exception as e:
            log.warning("15-minute candle lookup failed: %s", e)
            return
        if len(closes) < 26:
            # The candle that just closed is often missing for a few seconds.
            # Do not store "no move"; the next check can still bid this window.
            log.warning("%s15m candle through the open of %s is not ready (%d bars); trying again",
                        self.tag, self.market.ticker, len(closes))
            return
        st = self.cfg.strategy
        side = reversal_side(closes, st.reversal_z, st.reversal_max_vol, st.reversal_usd)
        self.prev_result = side or "none"  # "none" = checked, no signal this window
        vr = vol_ratio(closes)
        z = move_sizes(closes)
        if z:
            self.ledger.check(self.market.ticker, now - self.market.open_time.timestamp(),
                              z[0], z[1], vr, side, quote.yes_bid, quote.yes_ask)
        if side:
            why = side.upper()
        elif st.reversal_max_vol > 0 and vr is not None and vr > st.reversal_max_vol and reversal_side(closes, st.reversal_z, 0.0, st.reversal_usd):
            why = f"big move skipped, volatility {vr:.2f}x normal"
        else:
            why = "no big move"
        tag = f" [usd{st.reversal_usd:g}]" if st.reversal_usd > 0 else ""
        log.info("reversal check for %s: %s%s", self.market.ticker, why, tag)

    CROWD_CHECKPOINTS = (150, 450)  # seconds into the window
    CROWD_LOOKBACK = 120  # seconds of trades counted at each checkpoint (up to 3,000 trades)

    def maybe_crowd_snapshot(self, m: Market, quote, secs_since_open: float, now: float) -> None:
        """Log taker flow over the 2 minutes before fixed points in the window."""
        for cp in self.CROWD_CHECKPOINTS:
            key = int(m.open_time.timestamp()) * 1000 + cp
            if secs_since_open >= cp and secs_since_open < cp + 60 and key not in self.crowd_done:
                self.crowd_done.add(key)
                side = self.prev_result if self.prev_result in ("yes", "no") else None
                t = asyncio.create_task(self._crowd_snapshot(m, quote, cp, int(now), side))
                self._tasks.add(t)
                t.add_done_callback(self._tasks.discard)

    async def _crowd_snapshot(self, m: Market, quote, cp: int, now: int, bot_side) -> None:
        try:
            trades = await self.kalshi.trades(m.ticker, now - self.CROWD_LOOKBACK, now, max_pages=3)
        except Exception as e:
            log.warning("crowd trade lookup failed: %s", e)
            return
        f = flow_from_trades(trades)
        span = None
        if trades:  # newest first; busy windows hit the page cap, so record what was covered
            try:
                ts = [datetime.fromisoformat(t["created_time"].replace("Z", "+00:00")).timestamp()
                      for t in (trades[0], trades[-1])]
                span = round(ts[0] - ts[1], 1)
            except (KeyError, ValueError):
                pass
        self.ledger.crowd(m.ticker, cp, f.yes_contracts, f.no_contracts, f.trades,
                          quote.yes_bid, quote.yes_ask, bot_side, span)
        share = f.yes_share
        log.info("crowd %ds into %s: %d trades over %ss, %s", cp, m.ticker, f.trades, span,
                 "no volume" if share is None else f"{share:.0%} of taker contracts on YES")

    # ---- prices ----

    async def get_quote(self, ticker: str, now: float):
        """The live price when the stream is healthy, else a normal request."""
        if self.live:
            self.live.follow(ticker)
            if now - self._live_checked >= CHECK_EVERY and self.live.peek(ticker):
                self._live_checked = now
                t = asyncio.create_task(self._check_live(ticker))
                self._tasks.add(t)
                t.add_done_callback(self._tasks.discard)
            q = self.live.quote(ticker)
            if q:
                return q
        return await self.kalshi.orderbook(ticker)

    async def _check_live(self, ticker: str) -> None:
        """Compare the live book with a normal request; reconnect if they keep disagreeing."""
        since = time.time() - 1.0
        try:
            q = await self.kalshi.orderbook(ticker)
        except Exception:
            return
        await asyncio.sleep(1.0)  # let the stream catch up with that answer
        if not self.live or not self.live.peek(ticker):
            return
        self._live_wrong = 0 if self.live.agrees(q, since) else self._live_wrong + 1
        if self._live_wrong >= 3:
            self._live_wrong = 0
            self.live.restart("they disagreed with Kalshi's normal prices 3 times in a row")

    async def quick_look(self) -> None:
        """Between full ticks, when the live price moves: check the open swing trade's
        sell rules and the resting bid. New swing buys still wait for the full tick."""
        m, pos, now = self.market, self.position, time.time()
        if not m or not pos or not self.live:
            return
        secs_left = m.close_time.timestamp() - now
        quote = self.live.peek(m.ticker)
        if quote is None or secs_left < 2:
            return
        if self.resting:
            await self._check_resting(quote, pos, now)
        elif self.cfg.strategy.mode == "swing" and pos.count > 0 and self.last_fair and self.last_fair[0] == m.ticker:
            p = self.last_fair[1]
            intent = decide_swing(self.swing, self.vol.sigma_per_sec, p, quote, pos, secs_left, self.swing_cfg,
                                  self.cfg.risk.max_contracts_per_window, self.cfg.risk.max_dollars_per_window)
            # Only when the shown bid covers the whole trade, so paper can't sell into the same few contracts repeatedly.
            if intent is not None and intent.action == "sell" and intent.count >= int(pos.count):
                await self._act(intent, quote, pos, p, secs_left, now)

    async def wait_for_next_tick(self, secs: float) -> None:
        """Sleep until the next full tick, waking for price moves while a trade or bid is open."""
        end = time.monotonic() + secs
        while not self._stop.is_set():
            left = end - time.monotonic()
            if left <= 0:
                return
            can_sell = self.cfg.strategy.mode == "swing" and self.position and self.position.count > 0
            busy = self.live and self.live.ready and (self.resting or can_sell)
            if not busy:
                try:
                    await asyncio.wait_for(self._stop.wait(), left)
                except asyncio.TimeoutError:
                    pass
                return
            self.live.changed.clear()
            try:
                await asyncio.wait_for(self.live.changed.wait(), left)
            except asyncio.TimeoutError:
                return
            try:
                await self.quick_look()
            except Exception as ex:
                log.exception("quick look failed: %s", ex)
                await asyncio.sleep(max(0.0, end - time.monotonic()))
                return
            await asyncio.sleep(0.05)  # at most about 20 looks a second

    def poll_delay(self, now: float) -> float:
        """Seconds until the next full tick.

        Trend and reversal make one decision a window and hold to the result, so
        most of a window needs no fresh prices. Full speed stays on while a bet is
        possible, a bid is waiting, a bet waits for its result (it frees money for
        the other coins), and in the final minute (the fair-value log averages it).
        """
        poll, idle = self.cfg.poll_secs, min(self.cfg.idle_poll_secs, self.vol.max_gap)
        m, st = self.market, self.cfg.strategy
        if idle <= poll or st.mode not in ("trend", "reversal") or m is None or self.resting:
            return poll
        if any(p.trades for _, p in self.pending_settle):
            return poll
        entry_over = now - m.open_time.timestamp() > st.trend_entry_secs
        if not (self.entry_done or self.prev_result == "none" or entry_over):
            return poll
        left = min(idle, m.close_time.timestamp() - SETTLE_WINDOW_SECS - now)
        return max(1, int(left / poll + 1e-9)) * poll  # whole steps, so ticks keep their rhythm

    def _tick_failed(self, ex: Exception) -> None:
        """Log a failed tick: at once when it is new, then about once a minute while it lasts."""
        kind = type(ex)
        self._fails = self._fails + 1 if kind is self._fail_kind else 1
        self._fail_kind = kind
        if self._fails % 60 != 1:
            return
        if isinstance(ex, httpx.HTTPError):  # connection trouble: the traceback says nothing more
            log.warning("%scan't get prices (%s: %s); still trying", self.tag, kind.__name__, ex)
        else:
            log.error("%stick failed: %s", self.tag, ex, exc_info=ex)
        self.ledger.event("error", f"tick failed: {kind.__name__}: {ex}")

    def _tick_ok(self) -> None:
        if self._fails:
            log.info("%sworking again after %d failed checks", self.tag, self._fails)
            self._fails, self._fail_kind = 0, None

    # ---- one tick ----

    async def tick(self) -> None:
        now = time.time()
        self.risk.roll_day(now)
        await self.refresh_market(now)
        await self.check_settlements(now)
        if not self.market:
            return

        spot_task = asyncio.create_task(self.spot.poll())
        book_task = asyncio.create_task(self.get_quote(self.market.ticker, now))
        spot, quote = await spot_task, await book_task
        if spot is None:
            # The reversal decision comes from candles, not this tick. Keep
            # going so a resting bid can still fill and the entry is not skipped.
            log.warning("%sno spot price this tick", self.tag)
        else:
            self.vol.update(spot.ts, spot.price)
            self.swing.add(now, spot.price)

        m, pos = self.market, self.position
        secs_left = m.close_time.timestamp() - now
        secs_since_open = now - m.open_time.timestamp()
        if spot is not None and secs_left <= SETTLE_WINDOW_SECS:
            self.settle_prints.append(spot.price)
        self.maybe_crowd_snapshot(m, quote, secs_since_open, now)
        trend = self.cfg.strategy.mode in ("trend", "reversal")
        if self.cfg.strategy.mode == "trend":
            await self.update_prev_result(now)
        elif self.cfg.strategy.mode == "reversal":
            await self.update_reversal_side(now, quote)
        why = "reversal after big move" if self.cfg.strategy.mode == "reversal" else None
        if why and self.cfg.strategy.reversal_usd > 0:
            why += f" usd{self.cfg.strategy.reversal_usd:g}"
        if spot is None or m.strike is None or not self.vol.ready:
            if trend:
                intent = decide_trend(
                    self.prev_result, quote, pos, secs_since_open, secs_left, self.cfg.strategy,
                    self.cfg.risk.max_contracts_per_window, self.cfg.risk.max_dollars_per_window, why,
                )
                await self._act(intent, quote, pos, None, secs_left, now)
            elif self.resting:
                await self._check_resting(quote, pos, now)
            return

        obs_n = len(self.settle_prints)
        fv = fair_value(
            spot.price,
            m.strike,
            self.vol.sigma_per_sec,
            secs_left,
            observed_avg=(sum(self.settle_prints) / obs_n) if obs_n else None,
            observed_count=obs_n,
            vol_multiplier=self.cfg.strategy.vol_multiplier,
        )
        self.last_fair = (m.ticker, fv.p_yes)
        e = entry_edges(fv.p_yes, quote)
        self.ledger.signal(
            ts=now, ticker=m.ticker, secs_left=secs_left, spot=spot.price, strike=m.strike,
            sigma=self.vol.sigma_per_sec, fair_p=fv.p_yes, yes_bid=quote.yes_bid, yes_ask=quote.yes_ask,
            edge_yes=e.yes, edge_no=e.no,
        )

        if trend:
            intent = decide_trend(
                self.prev_result, quote, pos, secs_since_open, secs_left, self.cfg.strategy,
                self.cfg.risk.max_contracts_per_window, self.cfg.risk.max_dollars_per_window, why,
            )
        elif self.cfg.strategy.mode == "swing":
            intent = decide_swing(
                self.swing, self.vol.sigma_per_sec, fv.p_yes, quote, pos, secs_left, self.swing_cfg,
                self.cfg.risk.max_contracts_per_window, self.cfg.risk.max_dollars_per_window,
            )
        else:
            intent = decide(
                fv.p_yes, quote, pos, secs_left, secs_since_open, self.cfg.strategy,
                self.cfg.risk.max_contracts_per_window, self.cfg.risk.max_dollars_per_window,
            )
        await self._act(intent, quote, pos, fv.p_yes, secs_left, now)

    async def _check_resting(self, quote, pos, now) -> None:
        """Paper maker entry: fill, keep waiting, or cancel the resting bid."""
        if not self.resting:
            return
        bid, placed = self.resting
        # Expiry first: after an outage or a sleeping computer, the bid was gone before this price appeared.
        if now - placed > self.cfg.strategy.maker_wait_secs:
            log.info("%smaker bid %s @ %.3f not filled in %ds; skipping this window",
                     self.tag, bid.outcome, bid.price, self.cfg.strategy.maker_wait_secs)
            self.resting = None
        elif maker_filled(bid.outcome, bid.price, quote):
            fill = Fill(bid.ticker, bid.outcome, "buy", float(bid.count), bid.price, 0.0, "paper-maker")
            pos.apply(fill)
            self.ledger.fill(self.cfg.mode, fill, bid.reason + " (maker)")
            self.ledger.entry_filled(bid.ticker)
            log.info("%s[paper] maker bid filled: buy %s x%d @ %.3f, no fee", self.tag, bid.outcome, bid.count, bid.price)
            self.resting = None

    async def _act(self, intent, quote, pos, fair_p, secs_left, now) -> None:
        await self._check_resting(quote, pos, now)
        if intent is None:
            return
        one_shot = self.cfg.strategy.mode in ("trend", "reversal")
        if one_shot and (self.entry_done or self.resting):
            return
        unsettled = sum(p.cost + p.fees for _, p in self.pending_settle)
        # Trend and reversal do not use the live spot price. A stale ticker
        # must not block the entry; a stale book still does.
        spot_age = 0.0 if one_shot else self.spot.age(now)
        blocked = self.risk.check(intent, pos, spot_age, time.time() - quote.ts, unsettled)
        if blocked:
            log.info("blocked %s %s x%d @ %.3f: %s", intent.action, intent.outcome, intent.count, intent.price, blocked)
            return
        if one_shot and intent.action == "buy":
            limit = maker_bid(intent.outcome, quote) if self.cfg.strategy.entry == "maker" else None
            if self.cfg.strategy.entry == "maker":
                # Don't burn the one entry on an empty book. A bid often shows up
                # a few seconds into the window; keep trying until the entry period ends.
                if limit is None or limit <= 0:
                    log.info("%sno bid to join for %s yet; trying again this window", self.tag, intent.outcome)
                    return
                band_lo, band_hi = self.cfg.strategy.min_price, self.cfg.strategy.max_price
                if not (band_lo <= limit <= band_hi):
                    if getattr(self, "_band_logged", None) != intent.ticker:
                        self._band_logged = intent.ticker
                        log.info("%sbid %.3f for %s is outside %.2f-%.2f; trying again this window",
                                 self.tag, limit, intent.outcome, band_lo, band_hi)
                    return
                n = min(intent.count, whole_contracts(self.cfg.risk.max_dollars_per_window, limit))
                if n <= 0:
                    return
                self.entry_done = True
                self.ledger.entry_signal(intent.ticker, intent.outcome, intent.count, intent.price, limit)
                self.resting = (OrderIntent(intent.ticker, intent.outcome, "buy", n, limit, intent.reason), now)
                log.info("%s[paper] resting maker bid: buy %s x%d @ %.3f (ask %.3f)", self.tag, intent.outcome, n, limit, intent.price)
                return
            self.entry_done = True
            self.ledger.entry_signal(intent.ticker, intent.outcome, intent.count, intent.price, None)
        try:
            fill = await self.executor.execute(intent, quote)
        except Exception as ex:
            log.error("order failed: %s", ex)
            self.ledger.event("error", f"order failed: {ex}")
            return
        if fill.count > 0:
            pos.apply(fill)
            self.ledger.fill(self.cfg.mode, fill, intent.reason)
            log.info(
                "%s[%s] %s %s x%g @ %.3f fee %.4f (fair %s, %s, %.0fs left)",
                self.tag, self.cfg.mode, fill.action, fill.outcome, fill.count, fill.price, fill.fee,
                "n/a" if fair_p is None else f"{fair_p:.3f}", intent.reason, secs_left,
            )

    async def run(self) -> None:
        log.info("%sstarting in %s mode, %s strategy, against %s", self.tag, self.cfg.mode.upper(), self.cfg.strategy.mode, self.cfg.rest_base)
        self.recover_unsettled()
        self.spot.start()
        # Spread several bots' requests apart instead of hitting Kalshi in lockstep.
        await asyncio.sleep(random.uniform(0, self.cfg.poll_secs))
        n = 0
        while not self._stop.is_set():
            start = time.monotonic()
            try:
                await self.tick()
                if self.market:  # without one, a tick between lookups asks Kalshi nothing and proves nothing
                    self._tick_ok()
            except Exception as ex:
                self._tick_failed(ex)
            n += 1
            if n % 30 == 0:
                self.ledger.commit()
            if time.time() - self._last_prune > 3600:
                self._last_prune = time.time()
                self.ledger.prune(self._last_prune)
            halted = self.risk.halted_reason()
            # Wait until this window's and earlier windows' trades are settled and saved.
            unsaved = (self.position and self.position.trades) or any(p.trades for _, p in self.pending_settle)
            if halted and not unsaved:
                log.warning("halting: %s", halted)
                break
            await self.wait_for_next_tick(max(0.0, self.poll_delay(time.time()) - (time.monotonic() - start)))


async def amain() -> None:
    cfg = config_mod.from_env()
    bot = Bot(cfg)
    loop = asyncio.get_running_loop()
    for s in (os_signal.SIGINT, os_signal.SIGTERM):
        try:
            loop.add_signal_handler(s, bot.stop)
        except NotImplementedError:  # Windows
            pass
    try:
        await bot.run()
    finally:
        await bot.close()


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # one line per request is ~70 MB a day
    asyncio.run(amain())


if __name__ == "__main__":
    main()
