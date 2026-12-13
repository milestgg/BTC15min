"""EWMA volatility estimation from 1 Hz reference prices.

Per-second log returns r = ln(p_t / p_{t-dt}) are converted to a per-second variance
observation r^2 / dt (so gaps are handled by scaling the return variance by the elapsed
seconds under a random-walk assumption). The EWMA weight of an observation spanning
dt seconds is alpha = 1 - 0.5**(dt / halflife_s). The estimate is bias-corrected
(normalised by the accumulated weight), so it is usable right after warm-up.
"""

from __future__ import annotations

import math
from typing import Optional

SECONDS_PER_YEAR = 365.0 * 24 * 3600


class EwmaVolEstimator:
    def __init__(
        self,
        halflife_s: float,
        floor_annual: float,
        cap_annual: float,
        min_samples: int = 30,
        reset_gap_s: float = 900.0,
    ) -> None:
        self.halflife_s = float(halflife_s)
        self.floor_annual = float(floor_annual)
        self.cap_annual = float(cap_annual)
        self.min_samples = int(min_samples)
        self.reset_gap_s = float(reset_gap_s)
        self._last_ts: Optional[float] = None
        self._last_price: Optional[float] = None
        self._vsum = 0.0
        self._wsum = 0.0
        self.n_returns = 0

    # ------------------------------------------------------------------ #
    @classmethod
    def from_cfg(cls, cfg, long: bool = False) -> "EwmaVolEstimator":
        """Build from a PricingCfg (long=True uses vol_long_halflife_s)."""
        hl = cfg.vol_long_halflife_s if long else cfg.vol_halflife_s
        return cls(hl, cfg.vol_floor_annual, cfg.vol_cap_annual)

    def reset(self) -> None:
        self._last_ts = None
        self._last_price = None
        self._vsum = self._wsum = 0.0
        self.n_returns = 0

    def update(self, ts: float, price: float) -> None:
        if price is None or not math.isfinite(price) or price <= 0:
            return
        if self._last_ts is None or self._last_price is None:
            self._last_ts, self._last_price = ts, price
            return
        dt = ts - self._last_ts
        if dt <= 0:
            return  # duplicate / out of order
        if dt > self.reset_gap_s:
            self.reset()
            self._last_ts, self._last_price = ts, price
            return
        r = math.log(price / self._last_price)
        obs = r * r / dt
        alpha = 1.0 - 0.5 ** (dt / self.halflife_s)
        self._vsum = (1.0 - alpha) * self._vsum + alpha * obs
        self._wsum = (1.0 - alpha) * self._wsum + alpha
        self._last_ts, self._last_price = ts, price
        self.n_returns += 1

    # ------------------------------------------------------------------ #
    def raw_sigma_per_sec(self) -> Optional[float]:
        if self.n_returns < self.min_samples or self._wsum <= 0:
            return None
        return math.sqrt(max(self._vsum / self._wsum, 0.0))

    def _clamp(self, sigma: float) -> float:
        lo = self.floor_annual / math.sqrt(SECONDS_PER_YEAR)
        hi = self.cap_annual / math.sqrt(SECONDS_PER_YEAR)
        return min(max(sigma, lo), hi)

    def sigma_per_sec(self) -> Optional[float]:
        """Floored/capped per-second log-return sigma, or None during warm-up."""
        s = self.raw_sigma_per_sec()
        return None if s is None else self._clamp(s)

    def annualized(self) -> Optional[float]:
        s = self.sigma_per_sec()
        return None if s is None else s * math.sqrt(SECONDS_PER_YEAR)

    def sigma_or_default(self, default_annual: Optional[float] = None) -> float:
        """sigma per second, falling back to `default_annual` (annualized; default = floor) in warm-up."""
        s = self.sigma_per_sec()
        if s is not None:
            return s
        d = self.floor_annual if default_annual is None else default_annual
        return self._clamp(d / math.sqrt(SECONDS_PER_YEAR))
