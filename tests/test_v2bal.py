"""Crypto Quick v2's shared paper balance (kbot.v2bal)."""
import asyncio
import json
import time
from datetime import datetime, timezone

import pytest

import kbot.bot as bot_mod
from kbot import config as config_mod
from kbot import v2bal
from kbot.config import StrategyConfig
from kbot.models import Market, OrderIntent, Quote
from kbot.feeds import completed_closes
from kbot.signal import decide_trend


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(bot_mod, "read_only_auth", lambda: None)
    monkeypatch.chdir(tmp_path)
    for k, v in {"MODE": "paper", "STRATEGY": "reversal", "ENTRY": "maker", "MIN_PRICE": "0.15", "MAX_PRICE": "0.54",
                 "MAKER_WAIT_SECS": "180", "LIVE_PRICES": "0", "DB_PATH": "cq2.sqlite3", "KILL_FILE": "STOP_V2",
                 "MAX_DOLLARS_PER_WINDOW": "25", "MAX_CONTRACTS_PER_WINDOW": "170", "MAX_DATA_AGE_SECS": "3"}.items():
        monkeypatch.setenv(k, v)
    return tmp_path


def make(coins=("DOGE",), start=None, amount=250.0):
    start_ts, amt = v2bal.load_start(v2bal.STATE, amount, now=start)
    w = v2bal.Wallet(start_ts, amt)
    bots = v2bal.build(config_mod.from_env(), [(c, 0.001) for c in coins], w)
    for b in bots:
        b.spot.age = lambda now=None: 0.0
    return w, bots


def window(b, ticker, now):
    b.market = Market(ticker=ticker, open_time=datetime.fromtimestamp(now - 40, timezone.utc),
                      close_time=datetime.fromtimestamp(now + 860, timezone.utc), strike=0.1, status="active")
    b.position = bot_mod.Position(ticker=ticker)


def book(no_bid=0.48, yes_bid=0.50):
    return Quote(yes_bid=yes_bid, yes_bid_size=500, no_bid=no_bid, no_bid_size=500, ts=time.time())


def bid(b, ticker, now, side="no", count=48, q=None):  # 48 = Crypto Quick's $25 size at a .52 ask
    window(b, ticker, now)
    q = q or book()
    asyncio.run(b._act(OrderIntent(ticker, side, "buy", count, 0.52, "r"), q, b.position, None, 800, now))


def add_bet(b, ticker, ts, n, price, pnl=None):
    b.ledger.db.execute("INSERT INTO fills VALUES (?, 'paper', ?, 'no', 'buy', ?, ?, 0, 'paper-maker', 'r')",
                        (ts, ticker, n, price))
    if pnl is not None:
        b.ledger.db.execute("INSERT INTO settlements VALUES (?, 'paper', ?, 'no', 'no', ?, ?, 0)", (ts + 900, ticker, n, pnl))
    b.ledger.db.commit()


def test_wins_and_losses_move_the_balance_and_old_bets_do_not_count(env):
    now = time.time()
    w, (b,) = make(start=now - 3600)
    add_bet(b, "KXDOGE15M-26DEC262100-00", now - 7200, 50, 0.50, pnl=-25.0)  # before the start: not counted
    add_bet(b, "KXDOGE15M-26DEC262200-00", now - 3000, 50, 0.50, pnl=25.0)
    add_bet(b, "KXDOGE15M-26DEC262215-15", now - 2000, 40, 0.40, pnl=-16.0)
    assert w.balance() == pytest.approx(259.0) and w.available() == pytest.approx(259.0)


def test_open_bets_and_waiting_bids_are_not_available(env):
    now = time.time()
    w, (b, s) = make(("DOGE", "SOL"), start=now - 3600)
    add_bet(b, "KXDOGE15M-26DEC262230-30", now - 100, 50, 0.50)  # open: $25
    bid(s, "KXSOL15M-26DEC262245-45", now)  # waits: 48 @ .48 = $23.04
    assert s.resting[0].count == 48
    assert w.balance() == pytest.approx(250.0)
    assert w.available() == pytest.approx(250 - 25 - 23.04)


def test_simultaneous_signals_never_spend_the_same_money_and_short_final_bet(env):
    now = time.time()
    w, (a, b, c) = make(("DOGE", "SOL", "XRP"), amount=30.0, start=now - 10)
    bid(a, "KXDOGE15M-26DEC262245-45", now)
    bid(b, "KXSOL15M-26DEC262245-45", now)
    bid(c, "KXXRP15M-26DEC262245-45", now)
    assert a.resting[0].count == 48  # the usual Crypto Quick bet, $23.04
    assert b.resting[0].count == 14  # $6.96 left -> 14 whole contracts at .48 ($6.72)
    assert c.resting is None and not c.entry_done  # nothing left: no bid, may try again
    assert w.available() == pytest.approx(30 - 23.04 - 6.72)
    ev = [m for (m,) in b.ledger.db.execute("SELECT message FROM events")]
    assert any("cut 48 -> 14" in m for m in ev)


def test_too_little_for_one_contract_then_retry_when_money_frees(env):
    now = time.time()
    w, (a, b) = make(("DOGE", "SOL"), amount=23.2, start=now - 10)
    bid(a, "KXDOGE15M-26DEC262245-45", now)  # 48 @ .48 = 23.04, leaves 0.16
    bid(b, "KXSOL15M-26DEC262245-45", now)
    assert b.resting is None and not b.entry_done
    assert [m for (m,) in b.ledger.db.execute("SELECT message FROM events")][0].startswith("balance: no bid")
    # DOGE's bid goes unfilled and is cancelled at 180 s: its money comes back and SOL can bid in the same window.
    asyncio.run(a._check_resting(book(), a.position, now + 181))
    assert a.resting is None
    assert w.available() == pytest.approx(23.2)
    asyncio.run(b._act(OrderIntent("KXSOL15M-26DEC262245-45", "no", "buy", 48, 0.52, "r"), book(), b.position, None, 700,
                       now + 182))
    assert b.resting[0].count == 48


def test_fill_keeps_money_used_until_settled(env):
    now = time.time()
    w, (a,) = make(amount=250.0, start=now - 10)
    bid(a, "KXDOGE15M-26DEC262245-45", now)
    asyncio.run(a._check_resting(book(no_bid=0.40, yes_bid=0.52), a.position, now + 5))  # NO ask .48: filled
    assert a.resting is None
    assert w.balance() == pytest.approx(250.0) and w.available() == pytest.approx(250 - 23.04)
    a.ledger.settlement("paper", "KXDOGE15M-26DEC262245-45", "no", "no", 48, 48 - 23.04, 0)
    assert w.balance() == pytest.approx(274.96) and w.available() == pytest.approx(274.96)


def test_restart_rebuilds_the_same_balance_and_never_resets(env):
    now = time.time()
    w, (a,) = make(start=now - 86400 * 2)  # started two days ago: no reset at midnight
    add_bet(a, "KXDOGE15M-26DEC262300-00", now - 86400 * 1.5, 50, 0.50, pnl=-25.0)
    add_bet(a, "KXDOGE15M-26DEC270100-00", now - 3600, 50, 0.40, pnl=30.0)
    add_bet(a, "KXDOGE15M-26DEC270200-00", now - 60, 50, 0.40)
    before = (w.balance(), w.available())
    a.ledger.db.close()
    w2, (a2,) = make(amount=250.0)  # restart: start comes from v2_balance.json, not now
    assert json.loads((env / v2bal.STATE).read_text())["start_ts"] == pytest.approx(now - 86400 * 2)
    assert before == pytest.approx((255.0, 235.0))
    assert (w2.balance(), w2.available()) == pytest.approx(before)


def test_empty_book_does_not_burn_the_entry_then_a_bid_rests(env):
    now = time.time()
    w, (b,) = make(start=now - 10)
    ticker = "KXDOGE15M-26DEC262245-45"
    window(b, ticker, now)
    empty = Quote(yes_bid=None, yes_bid_size=0, no_bid=None, no_bid_size=0, ts=now)
    asyncio.run(b._act(OrderIntent(ticker, "no", "buy", 48, 0.52, "r"), empty, b.position, None, 800, now))
    assert b.resting is None and not b.entry_done
    asyncio.run(b._act(OrderIntent(ticker, "no", "buy", 48, 0.52, "r"), book(), b.position, None, 790, now + 1))
    assert b.entry_done and b.resting is not None
    assert b.resting[0].count == 48 and b.resting[0].price == pytest.approx(0.48)
    assert w.available() == pytest.approx(250 - 48 * 0.48)


def test_thin_ask_does_not_shrink_a_maker_bid():
    maker = StrategyConfig(mode="reversal", entry="maker", min_price=0.15, max_price=0.54,
                           trend_entry_secs=180, skip_last_secs=20)
    taker = StrategyConfig(mode="reversal", entry="taker", min_price=0.15, max_price=0.54,
                           trend_entry_secs=180, skip_last_secs=20)
    # NO ask is 0.52, but only 2 contracts are offered. A maker bid does not take those.
    q = Quote(yes_bid=0.48, yes_bid_size=2, no_bid=0.47, no_bid_size=2, ts=time.time())
    pos = bot_mod.Position(ticker="T")
    intent = decide_trend("no", q, pos, 30, 800, maker, 170, 25)
    assert intent is not None and intent.count == 48
    small = decide_trend("no", q, pos, 30, 800, taker, 170, 25)
    assert small is not None and small.count == 2


def test_bid_outside_the_price_band_is_not_rested(env):
    now = time.time()
    w, (b,) = make(start=now - 10)
    ticker = "KXDOGE15M-26DEC262245-45"
    window(b, ticker, now)
    # NO ask is 0.30 (in band). The NO bid is 0.05, which is not a 15c-54c contract.
    q = Quote(yes_bid=0.70, yes_bid_size=100, no_bid=0.05, no_bid_size=100, ts=now)
    asyncio.run(b._act(OrderIntent(ticker, "no", "buy", 48, 0.30, "r"), q, b.position, None, 800, now))
    assert b.resting is None and not b.entry_done
    assert w.available() == pytest.approx(250)


def test_a_missing_boundary_candle_is_not_a_finished_check():
    end = 1_700_000_000 // 900 * 900

    def row(start, close):
        return [start, close, close, close, close, 1]

    ready = [row(end - 900 * (i + 1), 100 - i) for i in range(30)]
    closes = completed_closes(ready, end)
    assert closes[-1] == 100 and len(closes) == 30
    stale = [r for r in ready if r[0] != end - 900]
    assert completed_closes(stale, end) == []
    forming = ready + [row(end, 50)]  # the new window's candle has not closed
    assert completed_closes(forming, end)[-1] == 100


def test_short_candle_history_does_not_lock_the_window(env, monkeypatch):
    now = time.time()
    _, (b,) = make(start=now - 10)
    window(b, "KXDOGE15M-26DEC262245-45", now)
    b._last_prev_check = 0

    async def short(*_a, **_k):
        return [0.1, 0.1]

    monkeypatch.setattr(bot_mod, "closes_15m_before", short)
    asyncio.run(b.update_reversal_side(now, book()))
    assert b.prev_result is None


def test_no_spot_still_fills_a_resting_bid(env):
    now = time.time()
    _, (b,) = make(start=now - 30)
    ticker = "KXDOGE15M-26DEC262245-45"
    bid(b, ticker, now)
    assert b.resting is not None

    async def no_spot():
        return None

    async def filled_book(_ticker, _now):
        return book(no_bid=0.40, yes_bid=0.52)

    async def noop(*_a, **_k):
        return None

    b.spot.poll = no_spot
    b.get_quote = filled_book
    b.refresh_market = noop
    b.check_settlements = noop
    b.update_reversal_side = noop
    asyncio.run(b.tick())
    assert b.resting is None
    assert b.position.count == 48


def test_restart_settles_an_open_bet_and_does_not_buy_it_again(env):
    now = time.time()
    _, (a,) = make(start=now - 2000)
    current = "KXDOGE15M-26DEC262245-45"
    older = "KXDOGE15M-26DEC262230-30"
    add_bet(a, current, now - 50, 48, 0.48)  # still this window
    add_bet(a, older, now - 900, 10, 0.40)  # closed; Kalshi says the other side won
    a.ledger.db.close()
    w2, (a2,) = make()
    a2.recover_unsettled()
    assert {m.ticker for m, _ in a2.pending_settle} == {current, older}
    a2._claim_current(Market(ticker=current, open_time=datetime.fromtimestamp(now - 40, timezone.utc),
                             close_time=datetime.fromtimestamp(now + 860, timezone.utc), strike=0.1, status="active"))
    assert [m.ticker for m, _ in a2.pending_settle] == [older]
    assert a2.entry_done and a2.position.count == 48

    async def result(_ticker):
        return {"result": "yes", "expiration_value": "1"}

    a2.kalshi.market = result
    asyncio.run(a2.check_settlements(time.time()))
    assert a2.pending_settle == []
    # 10 no-contracts at 0.40 lose $4. The 48-contract bet is still open, so its $23.04 stays reserved.
    assert w2.balance() == pytest.approx(246)
    assert w2.available() == pytest.approx(246 - 23.04)
    asyncio.run(a2._act(OrderIntent(current, "no", "buy", 48, 0.52, "r"), book(), a2.position, None, 800, now))
    assert a2.resting is None and a2.position.count == 48
