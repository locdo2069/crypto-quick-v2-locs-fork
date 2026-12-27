"""Fixes and efficiency changes: balance cap, bid expiry, candles, polling rate, logging, housekeeping."""
import asyncio
import logging
import shutil
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

import kbot.bot as bot_mod
from kbot import v2bal
from kbot.feeds import completed_closes
from kbot.models import OrderIntent
import kbot.signal
from test_v2bal import add_bet, bid, book, env, make, window  # noqa: F401 (env is a fixture)

TICKER = "KXDOGE15M-26DEC262245-45"


# ---- money ----

def test_taker_bets_cannot_spend_more_than_the_balance(env, monkeypatch):
    monkeypatch.setenv("ENTRY", "taker")
    now = time.time()
    w, (b,) = make(amount=10.0, start=now - 10)
    window(b, TICKER, now)
    asyncio.run(b._act(OrderIntent(TICKER, "no", "buy", 50, 0.50, "r"), book(), b.position, None, 800, now))
    assert 0 < b.position.count < 20  # 20 x .50 is $10 before the fee, so the fee must fit too
    assert w.available() >= 0


def test_taker_bet_is_skipped_when_nothing_is_left(env, monkeypatch):
    monkeypatch.setenv("ENTRY", "taker")
    now = time.time()
    w, (b,) = make(amount=0.30, start=now - 10)
    window(b, TICKER, now)
    asyncio.run(b._act(OrderIntent(TICKER, "no", "buy", 50, 0.50, "r"), book(), b.position, None, 800, now))
    assert b.position.count == 0 and not b.entry_done
    assert w.available() == pytest.approx(0.30)


def test_whole_contracts_is_not_one_short_from_float_rounding():
    assert kbot.signal.whole_contracts(25, 0.20) == 125  # 25 // 0.2 is 124
    assert kbot.signal.whole_contracts(25, 0.48) == 52
    assert kbot.signal.whole_contracts(0.47, 0.48) == 0
    assert kbot.signal.whole_contracts(-3, 0.48) == 0
    assert kbot.signal.whole_contracts(25, 0) == 0


# ---- the resting bid ----

def test_an_expired_bid_is_cancelled_not_filled(env):
    """After an outage the first look can come long after the 180 s limit; the bid was already gone by then."""
    now = time.time()
    _, (b,) = make(start=now - 10)
    bid(b, TICKER, now)
    asyncio.run(b._check_resting(book(no_bid=0.40, yes_bid=0.52), b.position, now + 400))
    assert b.resting is None and b.position.count == 0


# ---- candles ----

def test_a_quarter_hour_without_trades_keeps_its_place():
    """Coinbase leaves out candles with no trades. Skipping them made "the last hour" longer than an hour."""
    end = 1_700_000_000 // 900 * 900
    rows = [[end - 900 * (i + 1), 1, 1, 1, 100 - i, 1] for i in range(6)]
    del rows[2]  # nothing traded in the quarter-hour that ended 30 minutes before `end`
    assert completed_closes(rows, end) == [95, 96, 97, 97, 99, 100]


def test_candle_lookups_slow_down_once_the_entry_period_is_over(env, monkeypatch):
    now = time.time()
    _, (b,) = make(start=now - 10)
    window(b, TICKER, now)
    calls = []

    async def none(*_a, **_k):
        calls.append(1)
        return []

    monkeypatch.setattr(bot_mod, "closes_15m_before", none)
    for t in range(40, 860):  # window() opens the market at now - 40
        asyncio.run(b.update_reversal_side(now - 40 + t, book()))
    assert len(calls) <= 65  # 3 s apart until 180 s, then once a minute; it used to be about 270


# ---- how often it asks ----

def test_polls_slowly_only_when_nothing_can_happen(env):
    now = time.time()
    _, (b,) = make(start=now - 10)
    assert b.poll_delay(now) == 1.0  # no market yet
    window(b, TICKER, now)  # 40 s in, 860 s left
    assert b.poll_delay(now) == 1.0  # move not checked yet
    b.prev_result = "yes"
    assert b.poll_delay(now) == 1.0  # signal, bid not placed yet
    b.prev_result = "none"
    assert b.poll_delay(now) == 5.0
    assert b.poll_delay(now + 797.5) == 2.0  # never sleeps into the final minute
    assert b.poll_delay(now + 830) == 1.0
    b.prev_result = "yes"
    assert b.poll_delay(now + 200) == 5.0  # entry period over
    bid(b, TICKER, now)
    assert b.poll_delay(now + 1) == 1.0  # a bid is waiting
    asyncio.run(b._check_resting(book(no_bid=0.40, yes_bid=0.52), b.position, now + 5))
    assert b.poll_delay(now + 6) == 5.0  # filled and held to the result
    b.pending_settle.append((b.market, b.position))
    assert b.poll_delay(now + 6) == 1.0  # an earlier bet is waiting for its result


def test_idle_polling_can_be_turned_off(env, monkeypatch):
    monkeypatch.setenv("IDLE_POLL_SECS", "1")
    now = time.time()
    _, (b,) = make(start=now - 10)
    window(b, TICKER, now)
    b.prev_result = "none"
    assert b.poll_delay(now) == 1.0


# ---- logging and housekeeping ----

def test_an_outage_is_logged_once_not_every_second(env, caplog):
    _, (b,) = make()
    with caplog.at_level(logging.INFO):
        for _ in range(50):
            b._tick_failed(httpx.ConnectTimeout("timed out"))
        b._tick_ok()
    lines = [r for r in caplog.records if r.name == "kbot"]
    assert len(lines) == 2 and lines[0].exc_info is None
    assert "50" in lines[1].getMessage()
    assert b.ledger.db.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 1


def test_an_outage_at_startup_does_not_flip_between_broken_and_working(env, monkeypatch, caplog):
    monkeypatch.setenv("POLL_SECS", "0.01")
    _, (b,) = make()
    b.spot.start = lambda: None
    n = []

    async def tick():  # with no market yet, every other tick is a wait between lookups
        n.append(1)
        if len(n) == 20:
            b.stop()
        if len(n) % 2:
            raise httpx.ConnectError("no network")

    b.tick = tick
    with caplog.at_level(logging.INFO):
        asyncio.run(b.run())
    text = [r.getMessage() for r in caplog.records]
    assert sum("can't get prices" in t for t in text) == 1 and not any("working again" in t for t in text)


def test_an_unexpected_error_still_shows_where_it_happened(env, caplog):
    _, (b,) = make()
    b._tick_failed(httpx.ConnectTimeout("timed out"))
    caplog.clear()
    try:
        raise KeyError("boom")
    except KeyError as e:
        b._tick_failed(e)  # a new kind of error is never hidden behind the outage
    assert caplog.records[-1].exc_info


def test_old_signal_rows_are_removed_while_running(env):
    _, (b,) = make()
    row = dict(ticker="T", secs_left=1, spot=1, strike=1, sigma=1, fair_p=1, yes_bid=1, yes_ask=1, edge_yes=1, edge_no=1)
    now = time.time()
    b.ledger.signal(ts=now - 3 * 86400, **row)
    b.ledger.signal(ts=now, **row)
    b.ledger.prune(now)
    assert b.ledger.db.execute("SELECT COUNT(*) FROM signals").fetchone()[0] == 1


def test_one_broken_coin_is_reported_at_once_and_the_rest_carry_on(env, monkeypatch, caplog):
    monkeypatch.setenv("COINS", "DOGE:0.001,SOL:0.001")
    seen = {}

    async def run(self):
        if self.tag == "DOGE ":
            raise RuntimeError("broken")
        await asyncio.sleep(0.3)
        seen["while running"] = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]

    monkeypatch.setattr(v2bal.BalanceBot, "run", run)
    asyncio.run(v2bal.amain())
    assert any("DOGE" in m for m in seen["while running"])


# ---- results ----

def test_show_results_compares_wins_with_the_price_paid(env):
    now = time.time()
    _, (b,) = make(start=now - 86400)
    for i in range(4):  # paid 40c each: needs 40% to break even, won 50%
        add_bet(b, f"KXDOGE15M-26DEC26220{i}-00", now - 5000 + i, 50, 0.40, pnl=30.0 if i % 2 else -20.0)
    b.ledger.db.close()
    root = Path(__file__).resolve().parent.parent
    (env / "data").mkdir()
    for f in [*env.glob("cq2_*"), env / v2bal.STATE]:
        shutil.copy(f, env / "data")
    shutil.copy(root / "show_results.py", env)
    out = subprocess.run([sys.executable, str(env / "show_results.py")], capture_output=True, text=True, check=True).stdout
    total = next(line for line in out.splitlines() if line.startswith("TOTAL"))
    assert "2-2" in total and "+20.00" in total and "won 50%" in total and "needed 40%" in total
