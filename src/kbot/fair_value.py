"""Fair probability that a KXBTC15M window settles YES.

Settlement: YES if the average of the 60 one-second BRTI prints in the last
minute is >= the target (the previous window's final average).

Model: over a few minutes BTC is close to a driftless random walk, so we treat
the price path as Brownian motion in dollar terms with per-second volatility
sigma (as a fraction of price). Then the settlement average is normal:

* More than 60 s left: the average equals the spot at the start of the
  averaging minute plus the average of a Brownian path over 60 s.
      mean = S
      var  = s^2 * (tau - 60) + s^2 * 60 / 3
* Inside the final minute with n prints already observed (mean A), m = 60 - n
  prints still to come over the remaining tau seconds:
      mean = (n * A + m * S) / 60
      var  = (m / 60)^2 * s^2 * tau / 3
where s = sigma * S is the dollar volatility per sqrt(second).
"""

from __future__ import annotations

import math
from dataclasses import dataclass

SETTLE_WINDOW_SECS = 60


def norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


@dataclass(frozen=True)
class FairValue:
    p_yes: float
    mean: float  # expected settlement average
    stdev: float  # stdev of settlement average, dollars


def fair_value(
    spot: float,
    strike: float,
    sigma_per_sec: float,
    secs_left: float,
    observed_avg: float | None = None,
    observed_count: int = 0,
    vol_multiplier: float = 1.0,
    window: int = SETTLE_WINDOW_SECS,
) -> FairValue:
    """Probability the settlement average ends >= strike.

    `observed_avg` / `observed_count` are the mean and count of composite
    prices already captured inside the final averaging minute.
    """
    if spot <= 0 or strike <= 0:
        raise ValueError("spot and strike must be positive")
    secs_left = max(0.0, secs_left)
    s = max(sigma_per_sec, 0.0) * vol_multiplier * spot

    if secs_left > window:
        mean = spot
        var = s * s * (secs_left - window) + s * s * window / 3.0
    else:
        n = max(0, min(observed_count, window))
        if observed_avg is None:
            n = 0
        m = window - n
        mean = ((n * observed_avg if n else 0.0) + m * spot) / window
        var = (m / window) ** 2 * s * s * secs_left / 3.0

    stdev = math.sqrt(max(var, 0.0))
    if stdev < 1e-9:
        p = 1.0 if mean >= strike else 0.0
    else:
        p = norm_cdf((mean - strike) / stdev)
    return FairValue(p_yes=p, mean=mean, stdev=stdev)
