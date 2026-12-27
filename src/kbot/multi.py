"""Several coins in one paper bot: the explorer rule run separately on each coin.

COINS lists the coins, e.g. "ETH,SOL" (each uses its own std-dev test, like
explorer) or "ETH:3.75,SOL:0.15" (a fixed 15-minute dollar move per coin, and
twice that over an hour, like Explorer Quick). Coin X trades Kalshi's KXX15M
series against Coinbase's X-USD price. Each coin keeps its own record
(DB_PATH crypto.sqlite3 -> crypto_eth.sqlite3, ...) and has no daily loss limit
(paper only). The coins share one kill file, so the whole bot
stops together. Every other setting comes from the usual environment variables.

    COINS=ETH,SOL python -m kbot.multi
"""
from __future__ import annotations

import asyncio
import dataclasses
import logging

from . import config as config_mod
from .bot import Bot

log = logging.getLogger("kbot.multi")


def parse_coins(text: str) -> list[tuple[str, float]]:
    """'ETH:3.75, sol' -> [('ETH', 3.75), ('SOL', 0.0)]."""
    out = []
    for part in text.split(","):
        name, _, usd = part.strip().partition(":")
        if name:
            out.append((name.strip().upper(), float(usd) if usd.strip() else 0.0))
    if not out:
        raise SystemExit("COINS is empty")
    return out


def coin_config(base: config_mod.Config, coin: str, usd: float) -> config_mod.Config:
    """One coin's settings: its own Kalshi series, Coinbase price, database and no daily loss limit."""
    strategy = dataclasses.replace(base.strategy, reversal_usd=usd)
    risk = dataclasses.replace(base.risk, max_daily_loss=float("inf"))  # paper only; checked in build()
    stem = base.db_path[:-8] if base.db_path.endswith(".sqlite3") else base.db_path
    return dataclasses.replace(base, series=f"KX{coin}15M", spot_product=f"{coin}-USD", strategy=strategy,
                               risk=risk, db_path=f"{stem}_{coin.lower()}.sqlite3")


def build(base: config_mod.Config, coins: list[tuple[str, float]]) -> list[Bot]:
    if base.mode != "paper":
        raise SystemExit("kbot.multi runs in paper mode only")
    bots = []
    for coin, usd in coins:
        b = Bot(coin_config(base, coin, usd))
        b.tag = f"{coin} "
        bots.append(b)
    return bots


async def amain() -> None:
    import os

    base = config_mod.from_env()
    coins = parse_coins(os.environ.get("COINS", ""))
    bots = build(base, coins)
    log.info("multi: %d coins (%s), no daily loss limit, records %s", len(bots),
             ", ".join(f"{c}" + (f" ${u:g}" if u else "") for c, u in coins), ", ".join(b.cfg.db_path for b in bots))

    async def one(i: int, b: Bot) -> None:
        await asyncio.sleep(i * 0.13)  # stagger the coins' requests
        try:
            await b.run()
        finally:
            await b.close()

    results = await asyncio.gather(*(one(i, b) for i, b in enumerate(bots)), return_exceptions=True)
    for b, result in zip(bots, results):
        if isinstance(result, Exception):
            log.error("%sstopped", b.tag, exc_info=result)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    asyncio.run(amain())


if __name__ == "__main__":
    main()
