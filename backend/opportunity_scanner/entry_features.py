"""Entry-timing features shared by the scanner's entry gates and the offline entry study (backend.research.entry_study).

Everything here is a plain, transparent number computed from data the engine already has at time `now` (no look-ahead, no
learned model): order-flow alignment, short-horizon momentum of the contract bid and of the official BRTI price in the trade
direction, how far price has already moved off the swept extreme, structure confirmation, and distance to invalidation.
Using one implementation for both the study and the gates guarantees that a rule validated offline is the rule that trades.

Sign convention: every "signed" number is positive when it favours the trade (UP = +1, DOWN = -1).
"""

from __future__ import annotations

import bisect
from dataclasses import dataclass, field
from typing import Optional

from backend.core.config import Settings
from backend.core.models import AnalysisSnapshot, ContractQuote, Direction
from backend.market_structure.structure import recent_event

HIST_KEEP_S = 130.0  # history kept (>= the longest look-back, 60 s, plus slack)
MAX_GAP_S = 2.5  # a look-back sample older than this relative to the wanted time is treated as missing
BTC_LOOKBACKS_S = (5, 15, 30, 60)
BID_LOOKBACKS_S = (5, 15, 30)
STRUCT_MAX_AGE_BARS = 10  # same horizon the structure factor of the reversal score uses


class _Series:
    """Append-only (ts, value) series with bisect look-up of the latest sample at or before a time."""

    def __init__(self) -> None:
        self.ts: list[float] = []
        self.v: list[Optional[float]] = []

    def add(self, t: float, v: Optional[float], keep_s: float = HIST_KEEP_S) -> None:
        if self.ts and t < self.ts[-1]:
            return  # time never goes backwards (replay/live); ignore a stray out-of-order sample
        self.ts.append(t)
        self.v.append(v)
        if len(self.ts) > 4096 and self.ts[0] < t - keep_s:  # trim lazily
            i = bisect.bisect_left(self.ts, t - keep_s)
            del self.ts[:i], self.v[:i]

    def at(self, t: float) -> Optional[float]:
        i = bisect.bisect_right(self.ts, t) - 1
        if i < 0 or t - self.ts[i] > MAX_GAP_S:
            return None
        return self.v[i]

    def last(self) -> Optional[float]:
        return self.v[-1] if self.v else None


class EntryHistory:
    """Rolling per-tick history of the official BRTI analysis price and of each side's executable best bid / mid."""

    def __init__(self) -> None:
        self.price = _Series()
        self.bid: dict[str, _Series] = {"UP": _Series(), "DOWN": _Series()}
        self.mid: dict[str, _Series] = {"UP": _Series(), "DOWN": _Series()}

    def update(self, now: float, price: Optional[float], quotes: dict[str, ContractQuote]) -> None:
        self.price.add(now, price)
        for d, q in quotes.items():
            self.bid[d].add(now, q.bid)
            mid = (q.bid + q.ask) / 2.0 if (q.bid is not None and q.ask is not None) else None
            self.mid[d].add(now, mid)

    def btc_change(self, now: float, k: float) -> Optional[float]:
        """Official BRTI price now minus k seconds ago (USD), None if either end is missing."""
        a, b = self.price.last(), self.price.at(now - k)
        return None if a is None or b is None else a - b

    def bid_change(self, d: str, now: float, k: float) -> Optional[float]:
        """This side's best bid now minus k seconds ago ($/contract); None when no bid at either end."""
        a, b = self.bid[d].last(), self.bid[d].at(now - k)
        return None if a is None or b is None else a - b

    def mid_change(self, d: str, now: float, k: float) -> Optional[float]:
        a, b = self.mid[d].last(), self.mid[d].at(now - k)
        return None if a is None or b is None else a - b


@dataclass
class EntryFeatures:
    sgn: int
    atr: float
    # order flow, signed toward the trade (Coinbase flow; positive = flow supports the side)
    cvd_signed: float = 0.0  # CVD slope, BTC/min
    obi_signed: Optional[float] = None  # order-book imbalance in [-1, 1]
    aggr_signed: float = 0.0  # (buy_pressure - 0.5) * 2 in [-1, 1]
    # contract bid / mid change over k seconds ($/contract; + = the contract got more expensive to sell, i.e. rising)
    bid_chg: dict[int, Optional[float]] = field(default_factory=dict)
    mid_chg: dict[int, Optional[float]] = field(default_factory=dict)
    # official BRTI move in the trade direction over k seconds, in ATR units
    btc_mom_atr: dict[int, Optional[float]] = field(default_factory=dict)
    btc_mom_usd: dict[int, Optional[float]] = field(default_factory=dict)
    # reversal confirmation
    struct_event: str = ""  # "CHoCH" | "BOS" | "" (most recent in the trade direction within STRUCT_MAX_AGE_BARS on the confirm timeframes)
    struct_age_s: Optional[float] = None
    sweep_status: str = ""  # pending | confirmed | "" (no non-failed same-direction sweep in memory)
    sweep_age_s: Optional[float] = None
    sweep_quality: Optional[float] = None
    off_extreme_atr: Optional[float] = None  # price already moved this many ATR from the swept extreme, in the trade direction
    # geometry
    inv_dist_atr: Optional[float] = None  # distance from price to the invalidation level, ATR (positive = on the correct side)
    target_dist_atr: Optional[float] = None


def best_sweep(analysis: AnalysisSnapshot, d: Direction, now: float, memory_s: float):
    """Most recent non-failed same-direction sweep inside the sweep memory (None if none)."""
    want = "bullish" if d == "UP" else "bearish"
    mine = [s for s in analysis.sweeps if s.direction == want and s.status != "failed" and now - s.ts <= memory_s]
    return max(mine, key=lambda s: s.ts) if mine else None


def compute_entry_features(
    d: Direction,
    analysis: AnalysisSnapshot,
    hist: EntryHistory,
    now: float,
    atr: float,
    settings: Settings,
    btc_invalidation: Optional[float] = None,
    btc_target: Optional[float] = None,
) -> EntryFeatures:
    sgn = 1 if d == "UP" else -1
    atr = atr if atr and atr > 0 else 1e-9
    of = analysis.orderflow
    f = EntryFeatures(sgn=sgn, atr=atr)
    f.cvd_signed = sgn * float(of.cvd_slope or 0.0)
    f.obi_signed = None if of.obi is None else sgn * float(of.obi)
    f.aggr_signed = sgn * (float(of.buy_pressure) - 0.5) * 2.0
    for k in BID_LOOKBACKS_S:
        f.bid_chg[k] = hist.bid_change(d, now, k)
        f.mid_chg[k] = hist.mid_change(d, now, k)
    for k in BTC_LOOKBACKS_S:
        ch = hist.btc_change(now, k)
        f.btc_mom_usd[k] = None if ch is None else sgn * ch
        f.btc_mom_atr[k] = None if ch is None else sgn * ch / atr
    want = "bullish" if d == "UP" else "bearish"
    best: Optional[tuple[float, str, float]] = None  # (age_s, kind, ts)
    for tf in settings.structure.confirm_timeframes:
        st = analysis.structure.get(tf)
        for kind in ("CHoCH", "BOS"):
            ev = recent_event(st, want, now, STRUCT_MAX_AGE_BARS, (kind,))
            if ev is not None:
                age = max(0.0, now - (ev.ts + tf))
                if best is None or age < best[0]:
                    best = (age, kind, ev.ts)
    if best is not None:
        f.struct_event, f.struct_age_s = best[1], best[0]
    sw = best_sweep(analysis, d, now, float(settings.liquidity.sweep_memory_s))
    if sw is not None:
        f.sweep_status, f.sweep_age_s, f.sweep_quality = sw.status, now - sw.ts, sw.quality
        f.off_extreme_atr = sgn * (analysis.price - sw.extreme_price) / atr
    if btc_invalidation is not None:
        f.inv_dist_atr = sgn * (analysis.price - btc_invalidation) / atr
    if btc_target is not None:
        f.target_dist_atr = sgn * (btc_target - analysis.price) / atr
    return f
