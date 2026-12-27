"""SQLite log of every tick's signal, every fill, and every settled window."""

from __future__ import annotations

import sqlite3
import time

from .models import Fill

SCHEMA = """
CREATE TABLE IF NOT EXISTS signals (
    ts REAL, ticker TEXT, secs_left REAL, spot REAL, strike REAL,
    sigma REAL, fair_p REAL, yes_bid REAL, yes_ask REAL, edge_yes REAL, edge_no REAL
);
CREATE TABLE IF NOT EXISTS fills (
    ts REAL, mode TEXT, ticker TEXT, outcome TEXT, action TEXT,
    count REAL, price REAL, fee REAL, order_id TEXT, reason TEXT
);
CREATE TABLE IF NOT EXISTS settlements (
    ts REAL, mode TEXT, ticker TEXT PRIMARY KEY, result TEXT,
    outcome_held TEXT, contracts REAL, pnl REAL, fees REAL
);
CREATE TABLE IF NOT EXISTS results (
    ticker TEXT PRIMARY KEY, result TEXT, strike REAL, expiration_value TEXT
);
CREATE TABLE IF NOT EXISTS entries (
    ts REAL, ticker TEXT PRIMARY KEY, outcome TEXT, count REAL,
    taker_price REAL, maker_limit REAL, maker_filled INTEGER, fill_ts REAL
);
CREATE TABLE IF NOT EXISTS crowd (
    ts REAL, ticker TEXT, secs_in REAL, yes_contracts REAL, no_contracts REAL,
    trades INTEGER, yes_bid REAL, yes_ask REAL, bot_side TEXT, span_secs REAL,
    PRIMARY KEY (ticker, secs_in)
);
CREATE TABLE IF NOT EXISTS checks (
    ticker TEXT PRIMARY KEY, ts REAL, secs_in REAL, z15 REAL, z60 REAL,
    vol_ratio REAL, side TEXT, yes_bid REAL, yes_ask REAL
);
CREATE TABLE IF NOT EXISTS events (ts REAL, level TEXT, message TEXT);
CREATE INDEX IF NOT EXISTS signals_ticker ON signals(ticker);
CREATE INDEX IF NOT EXISTS fills_ticker_ts ON fills(ticker, ts);
CREATE INDEX IF NOT EXISTS fills_action_ts ON fills(action, ts);
CREATE INDEX IF NOT EXISTS settlements_ts ON settlements(ts);
"""


class Ledger:
    def __init__(self, path: str) -> None:
        self.db = sqlite3.connect(path, timeout=5.0)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.execute("PRAGMA busy_timeout=5000")
        self.db.executescript(SCHEMA)
        self.prune(time.time())

    def prune(self, now: float) -> None:
        """The signal log would grow forever; keep two days. Bets and results are never removed."""
        self.db.execute("DELETE FROM signals WHERE ts < ?", (now - 2 * 86400,))
        self.db.commit()

    def signal(self, **row) -> None:
        self.db.execute(
            "INSERT INTO signals VALUES (:ts,:ticker,:secs_left,:spot,:strike,:sigma,:fair_p,:yes_bid,:yes_ask,:edge_yes,:edge_no)",
            row,
        )

    def fill(self, mode: str, f: Fill, reason: str) -> None:
        self.db.execute(
            "INSERT INTO fills VALUES (?,?,?,?,?,?,?,?,?,?)",
            (time.time(), mode, f.ticker, f.outcome, f.action, f.count, f.price, f.fee, f.order_id, reason),
        )
        self.db.commit()

    def settlement(self, mode: str, ticker: str, result: str, outcome_held: str | None, contracts: float, pnl: float, fees: float) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO settlements VALUES (?,?,?,?,?,?,?,?)",
            (time.time(), mode, ticker, result, outcome_held, contracts, pnl, fees),
        )
        self.db.commit()

    def result(self, ticker: str, result: str, strike: float | None, expiration_value) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO results VALUES (?,?,?,?)",
            (ticker, result, strike, None if expiration_value is None else str(expiration_value)),
        )
        self.db.commit()

    def entry_signal(self, ticker: str, outcome: str, count: float, taker_price: float, maker_limit: float | None) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO entries VALUES (?,?,?,?,?,?,0,NULL)",
            (time.time(), ticker, outcome, count, taker_price, maker_limit),
        )
        self.db.commit()

    def entry_filled(self, ticker: str) -> None:
        self.db.execute("UPDATE entries SET maker_filled = 1, fill_ts = ? WHERE ticker = ?", (time.time(), ticker))
        self.db.commit()

    def crowd(self, ticker: str, secs_in: float, yes_c: float, no_c: float, n: int,
              yes_bid, yes_ask, bot_side, span_secs=None) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO crowd VALUES (?,?,?,?,?,?,?,?,?,?)",
            (time.time(), ticker, secs_in, yes_c, no_c, n, yes_bid, yes_ask, bot_side, span_secs),
        )
        self.db.commit()

    def check(self, ticker: str, secs_in: float, z15, z60, vr, side, yes_bid, yes_ask) -> None:
        self.db.execute(
            "INSERT OR IGNORE INTO checks VALUES (?,?,?,?,?,?,?,?,?)",
            (ticker, time.time(), secs_in, z15, z60, vr, side, yes_bid, yes_ask),
        )
        self.db.commit()

    def event(self, level: str, message: str) -> None:
        self.db.execute("INSERT INTO events VALUES (?,?,?)", (time.time(), level, message))
        self.db.commit()

    def open_fills(self) -> list[tuple]:
        """Buys and sells whose market has not been settled yet, oldest first."""
        return self.db.execute(
            "SELECT ticker, outcome, action, count, price, fee FROM fills "
            "WHERE ticker NOT IN (SELECT ticker FROM settlements) ORDER BY ts, rowid"
        ).fetchall()

    def commit(self) -> None:
        self.db.commit()

    def pnl_since(self, ts: float, mode: str) -> float:
        row = self.db.execute("SELECT COALESCE(SUM(pnl),0) FROM settlements WHERE ts >= ? AND mode = ?", (ts, mode)).fetchone()
        return float(row[0])
