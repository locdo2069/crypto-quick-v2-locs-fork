# Crypto Quick v2 (paper trading bot for Kalshi 15-minute crypto markets)

**Paper only.** This bot never places real orders and never spends real money. It reads public prices from
Kalshi and Coinbase, decides what it *would* bet, and records pretend bets and their results in local files.

## What it does

Kalshi lists a market every 15 minutes for each coin: "will the price be higher at the end of these 15 minutes?"
For six coins (XRP, ZEC, SOL, HYPE, DOGE, NEAR) the bot checks, at the start of each market, how far the coin
moved in the previous 15 minutes (and hour) on Coinbase. If the move is bigger than that coin's trigger, it bets
on a reversal: after a big rise it buys "no" (price ends lower), after a big fall it buys "yes".

- It joins the best bid (a maker bid) and waits up to 180 seconds. On paper the bid counts as filled when the
  asking price comes down to it. Unfilled bids are cancelled.
- Each bet is about $25, only at prices from 15c to 54c a contract, and is held until the market settles.
- It bets only from a pretend balance that starts at $250. Wins add to it, losses take from it, bids waiting
  to fill hold money, and a bet is cut down (or skipped) when there isn't enough. Nothing resets daily.

## Do I need a Kalshi account or API key?

No. Everything it needs is public. Without a key it reads Kalshi prices up to once a second instead of through
Kalshi's live price stream, which is the only difference. (If you do have a key, `src/kbot/keys.py` explains
where it looks for one; even then it only ever sends read requests.)

## Setup (Python 3.12)

Windows:

    py -3.12 -m venv .venv
    .venv\Scripts\python -m pip install -r requirements.txt

Mac / Linux:

    python3.12 -m venv .venv
    .venv/bin/python -m pip install -r requirements.txt

Optional check: `.venv\Scripts\python -m pytest -q` (Mac/Linux: `.venv/bin/python -m pytest -q`).

## Run and stop

- Windows: double-click `run.bat` (or run it from a terminal).
- Mac / Linux: `sh run.sh`
- Stop: press Ctrl+C, or create an empty file named `STOP` in the `data` folder (it then stops making new
  bets, lets open ones settle, and exits). Starting again carries on with the same records and balance.

Leave it running; markets open every 15 minutes, and many hours have no bets.

## Results

Everything is in the `data` folder: one database per coin (`cq2_xrp.sqlite3`, ...), and `v2_balance.json`,
which holds the starting balance and time (delete it, and the databases, to start over from $250).
The bot's window prints each check, bid, fill and settlement, with the balance after each settlement.

    .venv\Scripts\python show_results.py      (Mac/Linux: .venv/bin/python show_results.py)

prints won-lost and profit per coin, the total and the balance. Those numbers are the same ones the bot uses: only bets placed since `v2_balance.json`, with the fee included in open bets. Older rows still in the databases are not added in.

`won 52%, needed 47% (+/- 9%)` compares the win rate with the one that breaks even at the prices paid. The last
number is how much luck alone can move it, so a gap smaller than that doesn't show the rule works yet.

## Settings

All in `settings.env`:

| Setting | Value | Meaning |
|---|---|---|
| MODE | paper | the only mode this bot runs in |
| COINS | XRP:0.0019, ZEC:3.70, SOL:0.15, HYPE:0.21, DOGE:0.00013, NEAR:0.008 | coin and its trigger: the 15-minute dollar move (twice that over an hour) that counts as big |
| MAX_DOLLARS_PER_WINDOW | 25 | about $25 a bet |
| MIN_PRICE / MAX_PRICE | 0.15 / 0.54 | only buy contracts priced 15c to 54c |
| TREND_ENTRY_SECS | 180 | only bet in a market's first 3 minutes |
| MAKER_WAIT_SECS | 180 | cancel a bid that hasn't filled after 3 minutes |
| V2_BALANCE | 250 | starting pretend balance (used only the first time) |
| IDLE_POLL_SECS | 5 | seconds between price checks while no bet or bid can happen (1 = always once a second) |
| ENTRY | maker | join the best bid instead of buying at the ask |

Past paper results don't promise future ones, and paper fills are easier than real ones.
