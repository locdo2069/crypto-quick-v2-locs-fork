"""Realized volatility from irregular price samples (EWMA of variance per second)."""

from __future__ import annotations

import math


class EwmaVol:
    """Exponentially weighted variance of log returns, normalised per second.

    Each update adds r^2 / dt, so samples that arrive late or early are
    weighted correctly. `halflife_secs` sets how fast old data fades.
    """

    def __init__(
        self,
        halflife_secs: float = 600.0,
        floor_per_sec: float = 2e-5,
        initial_per_sec: float = 6e-5,
        max_gap_secs: float = 10.0,
    ) -> None:
        self.halflife = halflife_secs
        self.floor = floor_per_sec
        self.var = initial_per_sec**2
        self.max_gap = max_gap_secs
        self.samples = 0
        self._last_t: float | None = None
        self._last_p: float | None = None

    def update(self, t: float, price: float) -> None:
        if price <= 0:
            return
        if self._last_t is None or self._last_p is None:
            self._last_t, self._last_p = t, price
            return
        dt = t - self._last_t
        if dt <= 0:
            return
        if dt > self.max_gap:
            # A feed gap: restart from here instead of booking one huge jump.
            self._last_t, self._last_p = t, price
            return
        r = math.log(price / self._last_p)
        decay = 0.5 ** (dt / self.halflife)
        self.var = decay * self.var + (1.0 - decay) * (r * r / dt)
        self.samples += 1
        self._last_t, self._last_p = t, price

    @property
    def sigma_per_sec(self) -> float:
        return max(math.sqrt(self.var), self.floor)

    @property
    def ready(self) -> bool:
        return self.samples >= 120
