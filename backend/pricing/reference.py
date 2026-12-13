"""Settlement-window observations from the OFFICIAL raw per-second BRTI prints.

The whole engine prices directly off the official BRTI (Kalshi WS `cfbenchmarks_value`); there is no Coinbase proxy and no
proxy->BRTI basis. KXBTC15M settles on the simple average of the 60 one-second BRTI prints of the window ending at close:
the pricing functions model 60 samples at `close_eff-59 .. close_eff` (`close_eff = close - 1 s`, see
`Engine._pricing_market`); `window_observed` returns the ones already observed, taken straight from the recorded raw prints.

Kalshi's published rolling 60 s average (live_data) is deliberately NOT used here: it is only a cross-check of the settlement
value after the fact (`Engine._reconcile_settlements`).
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Mapping, Optional

from backend.core.models import KalshiMarket

AVG_N = 60  # settlement averaging length (seconds)
FILL_LOOKBACK_S = 30  # a missing second is forward-filled from a print at most this many seconds older


@dataclass
class WindowObs:
    """Observed-so-far part of the settlement window, in BRTI terms (official prints only)."""

    values: list[float] = field(default_factory=list)  # one value per window second F..last (model `observed` samples)
    n_official: int = 0  # window seconds that have a raw official print
    n_expected: int = 0  # window seconds that have elapsed (first..last)
    official_sum: Optional[float] = None  # sum of the official prints (seconds with a print)
    avg_so_far: Optional[float] = None  # mean of `values` (the observed part of the settlement average)
    n_raw: int = 0  # same as n_official (kept for the state/API field)
    last_official_sec: Optional[int] = None

    @property
    def coverage(self) -> Optional[float]:
        return None if self.n_expected <= 0 else self.n_official / self.n_expected


def window_observed(market: KalshiMarket, now: float, spot: Mapping[int, float]) -> WindowObs:
    """Observed samples of the settlement window from the official raw prints `spot` (integer second -> value).

    `market.close_ts` must be the time of the LAST averaged sample (Kalshi: close - 1 s); the window seconds are
    F = close-59 .. close. A sample at second t is observed once floor(now) >= t. A second without a print is forward-filled
    from the previous official print (at most `FILL_LOOKBACK_S` older); `n_official / n_expected` reports how many seconds had
    a real print (the engine disables signals when that is too low)."""
    w = int(market.settlement_window_s or AVG_N)
    first = int(math.ceil(market.close_ts)) - w + 1
    last = min(int(math.floor(now)), int(math.ceil(market.close_ts)))
    if last < first:
        return WindowObs()
    prev: Optional[float] = None
    for s in range(first - 1, first - 1 - FILL_LOOKBACK_S, -1):
        if s in spot:
            prev = spot[s]
            break
    vals: list[float] = []
    n_off = 0
    ssum = 0.0
    last_off: Optional[int] = None
    for s in range(first, last + 1):
        r = spot.get(s)
        if r is not None:
            prev = r
            n_off += 1
            ssum += r
            last_off = s
            vals.append(r)
        elif prev is not None:
            vals.append(prev)
    return WindowObs(
        values=vals, n_official=n_off, n_expected=last - first + 1, official_sum=ssum if n_off else None,
        avg_so_far=(sum(vals) / len(vals)) if vals else None, n_raw=n_off, last_official_sec=last_off,
    )


def settlement_from_prints(market: KalshiMarket, spot: Mapping[int, float], offset_s: float = 1.0, min_coverage: float = 0.8) -> Optional[float]:
    """Settlement value implied by the official raw prints: the simple average of the 60 per-second prints stamped
    close-offset-59 .. close-offset (unrounded), or None when fewer than `min_coverage` of the 60 seconds have a print."""
    w = int(market.settlement_window_s or AVG_N)
    last = int(math.ceil(market.close_ts)) - int(round(offset_s))
    vals = [spot[s] for s in range(last - w + 1, last + 1) if s in spot]
    if len(vals) < max(1, math.ceil(min_coverage * w)):
        return None
    return sum(vals) / len(vals)
