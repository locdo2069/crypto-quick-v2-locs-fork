"""Settings, read from environment variables (and an optional .env file).

Safety: MODE defaults to "paper". "live" also needs LIVE_CONFIRM set to the
exact phrase below, so a typo or a copied .env cannot send real-money orders.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

LIVE_CONFIRM_PHRASE = "I accept real-money risk"

PROD_REST = "https://external-api.kalshi.com/trade-api/v2"
DEMO_REST = "https://external-api.demo.kalshi.co/trade-api/v2"

SERIES = "KXBTC15M"


def load_dotenv(path: str | Path = ".env") -> None:
    """Minimal .env loader: KEY=VALUE lines, existing env vars win."""
    p = Path(path)
    if not p.is_file():
        return
    for raw in p.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        os.environ.setdefault(key, value)


def _f(name: str, default: float) -> float:
    return float(os.environ.get(name, default))


def _i(name: str, default: int) -> int:
    return int(os.environ.get(name, default))


@dataclass
class StrategyConfig:
    mode: str = "fair_value"  # fair_value | trend | reversal
    reversal_max_vol: float = 1.25  # reversal: skip when 6h vol > this x 2-day vol (0 = off)
    reversal_z: float = 2.0  # reversal: size of move (in recent std devs) to fade
    reversal_usd: float = 0.0  # reversal: fixed dollar move to fade instead (hour: 2x); 0 = off
    entry: str = "taker"  # trend/reversal: "taker" buys at the ask; "maker" (paper
                          # only) rests a bid at the best bid and pays no fee
    maker_wait_secs: int = 180  # maker: cancel the resting bid after this long
    trend_entry_secs: int = 180  # trend: only enter in a window's first N seconds
    min_edge: float = 0.05  # required edge after fees, in probability points
    max_edge: float = 0.25  # bigger "edges" are more likely stale data than mispricing
    exit_edge: float = 0.02  # sell early when the bid beats fair value by this
                             # (replaying the first run, early exits beat holding)
    vol_multiplier: float = 1.15  # widen the model's uncertainty a little
    min_price: float = 0.15  # don't buy contracts cheaper than this
    max_price: float = 0.85  # or dearer: 90-99c favourites showed no edge and
                             # one loss wipes out many small wins
    skip_first_secs: int = 60  # no trades in a window's first minute
    skip_last_secs: int = 20  # no new trades in the final seconds
    allow_early_exit: bool = True


@dataclass
class RiskConfig:
    max_contracts_per_window: int = 10
    max_dollars_per_window: float = 5.0
    max_daily_loss: float = 20.0
    max_trades_per_window: int = 2
    max_data_age_secs: float = 3.0
    kill_file: str = "STOP"


@dataclass
class Config:
    mode: str = "paper"  # paper | demo | live
    series: str = SERIES
    spot_product: str = "BTC-USD"  # Coinbase product for the coin behind `series`
    db_path: str = "kbot.sqlite3"
    poll_secs: float = 1.0
    idle_poll_secs: float = 5.0  # trend/reversal: slower checks while no bet or bid can happen
    key_id: str | None = None
    private_key_path: str | None = None
    strategy: StrategyConfig = field(default_factory=StrategyConfig)
    risk: RiskConfig = field(default_factory=RiskConfig)

    @property
    def rest_base(self) -> str:
        return DEMO_REST if self.mode == "demo" else PROD_REST

    @property
    def sends_orders(self) -> bool:
        return self.mode in ("demo", "live")

    def validate(self) -> None:
        if self.strategy.mode == "swing" and self.mode != "paper":
            raise SystemExit("STRATEGY=swing runs in paper mode only")
        if self.strategy.mode not in ("fair_value", "trend", "reversal", "swing"):
            raise SystemExit(f"STRATEGY must be fair_value, trend, reversal or swing, not {self.strategy.mode!r}")
        if self.strategy.entry not in ("taker", "maker"):
            raise SystemExit(f"ENTRY must be taker or maker, not {self.strategy.entry!r}")
        if self.strategy.entry == "maker" and self.mode != "paper":
            raise SystemExit("ENTRY=maker is simulated in paper mode only for now")
        if self.mode not in ("paper", "demo", "live"):
            raise SystemExit(f"MODE must be paper, demo or live, not {self.mode!r}")
        if self.sends_orders and not (self.key_id and self.private_key_path):
            raise SystemExit(
                f"MODE={self.mode} needs KALSHI_KEY_ID and KALSHI_PRIVATE_KEY_PATH "
                "(keep the key file outside this repo)."
            )
        if self.mode == "live" and os.environ.get("LIVE_CONFIRM") != LIVE_CONFIRM_PHRASE:
            raise SystemExit(
                "MODE=live refused: set LIVE_CONFIRM to the exact phrase "
                f"'{LIVE_CONFIRM_PHRASE}' to allow real-money orders."
            )


def from_env() -> Config:
    load_dotenv()
    s = StrategyConfig(
        mode=os.environ.get("STRATEGY", "fair_value").lower(),
        trend_entry_secs=_i("TREND_ENTRY_SECS", 180),
        reversal_z=_f("REVERSAL_Z", 2.0),
        reversal_usd=_f("REVERSAL_USD", 0.0),
        reversal_max_vol=_f("REVERSAL_MAX_VOL", 1.25),
        entry=os.environ.get("ENTRY", "taker").lower(),
        maker_wait_secs=_i("MAKER_WAIT_SECS", 180),
        min_edge=_f("MIN_EDGE", 0.05),
        max_edge=_f("MAX_EDGE", 0.25),
        exit_edge=_f("EXIT_EDGE", 0.02),
        vol_multiplier=_f("VOL_MULTIPLIER", 1.15),
        min_price=_f("MIN_PRICE", 0.15),
        max_price=_f("MAX_PRICE", 0.85),
        skip_first_secs=_i("SKIP_FIRST_SECS", 60),
        skip_last_secs=_i("SKIP_LAST_SECS", 20),
        allow_early_exit=os.environ.get("ALLOW_EARLY_EXIT", "true").lower() == "true",
    )
    r = RiskConfig(
        max_contracts_per_window=_i("MAX_CONTRACTS_PER_WINDOW", 10),
        max_dollars_per_window=_f("MAX_DOLLARS_PER_WINDOW", 5.0),
        max_daily_loss=_f("MAX_DAILY_LOSS", 20.0),
        max_trades_per_window=_i("MAX_TRADES_PER_WINDOW", 2),
        max_data_age_secs=_f("MAX_DATA_AGE_SECS", 3.0),
        kill_file=os.environ.get("KILL_FILE", "STOP"),
    )
    cfg = Config(
        mode=os.environ.get("MODE", "paper").lower(),
        db_path=os.environ.get("DB_PATH", "kbot.sqlite3"),
        series=os.environ.get("SERIES", SERIES),
        spot_product=os.environ.get("SPOT_PRODUCT", "BTC-USD"),
        poll_secs=_f("POLL_SECS", 1.0),
        idle_poll_secs=_f("IDLE_POLL_SECS", 5.0),
        key_id=os.environ.get("KALSHI_KEY_ID") or None,
        private_key_path=os.environ.get("KALSHI_PRIVATE_KEY_PATH") or None,
        strategy=s,
        risk=r,
    )
    cfg.validate()
    return cfg
