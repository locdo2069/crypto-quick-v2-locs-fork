"""Kalshi fee math for KXBTC15M.

Kalshi fee schedule (effective 2026-07-07):
    taker fee = round_up(0.07 * C * P * (1 - P))
    maker fee = round_up(M * 0.0175 * C * P * (1 - P)), M defaults to 0
KXBTC15M is not on the non-standard fee list, so resting (maker) fills pay 0.
"""

from __future__ import annotations

import math

TAKER_RATE = 0.07
MAKER_RATE = 0.0175
MAKER_MULTIPLIER = 0.0  # KXBTC15M is not on the non-standard list

# Kalshi computes the trade fee to $0.000001 and aligns balances to $0.0001
# (direct members) or $0.01 (non-direct). We round up to $0.0001, which is
# close to what direct members pay and slightly conservative otherwise.
FEE_PRECISION = 0.0001


def _round_up(x: float, step: float = FEE_PRECISION) -> float:
    # The small epsilon keeps float noise (e.g. 0.0175000000001) from
    # bumping an exact value up a whole step.
    return math.ceil(x / step - 1e-9) * step


def taker_fee(price: float, count: float = 1.0) -> float:
    """Fee in dollars for taking `count` contracts at `price` (dollars)."""
    if not 0.0 < price < 1.0 or count <= 0:
        return 0.0
    return _round_up(TAKER_RATE * count * price * (1.0 - price))


def maker_fee(price: float, count: float = 1.0) -> float:
    if not 0.0 < price < 1.0 or count <= 0 or MAKER_MULTIPLIER == 0:
        return 0.0
    return _round_up(MAKER_MULTIPLIER * MAKER_RATE * count * price * (1.0 - price))


def taker_fee_per_contract(price: float) -> float:
    """Unrounded per-contract taker fee, used for edge comparisons."""
    if not 0.0 < price < 1.0:
        return 0.0
    return TAKER_RATE * price * (1.0 - price)
