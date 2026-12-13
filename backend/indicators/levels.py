"""Support / resistance zones from swings, rejections and round numbers (+ optionally mapped book walls).

PRICE LEVELS COME ONLY FROM OFFICIAL BRTI PRICES: swings and rejections are measured on BRTI candles, round numbers are
absolute. Volume-derived prices (volume-profile nodes, VWAP) are Coinbase quantities and never produce a level. Coinbase book
walls are produced only when `levels.book_wall_mode == "mapped"`, with each wall price moved into BRTI space by the live
(official BRTI - Coinbase mid) difference of the current second (`wall_offset`); the default "off" drops them (exact)."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Optional, Sequence

import numpy as np

from backend.core.config import LevelsCfg
from backend.core.models import BookSnapshot, Candle, Zone
from backend.indicators.basic import tf_weight, to_arrays
from backend.market_structure.swings import detect_swings

SWING_N = 3
MIN_STRENGTH_FOR_NEAREST = 25.0


@dataclass(slots=True)
class _Cand:
    price: float
    source: str
    tf: int
    ts: Optional[float]
    weight: float = 0.0  # intrinsic 0..1 (volume node share, wall multiple, ...)
    persist: float = 0.0  # seconds (walls)


class WallTracker:
    """Light state that measures how long a book wall has been continuously visible (liquidity persistence)."""

    def __init__(self, max_gap_s: float = 10.0, forget_s: float = 60.0):
        self._seen: dict[tuple[str, int], list[float]] = {}
        self.max_gap_s = max_gap_s
        self.forget_s = forget_s

    def update(self, walls: list[tuple[str, float, float, float]], now: float) -> dict[tuple[str, int], float]:
        """walls: (side, price, size, multiple). Returns {(side, round(price)): persisted_seconds}."""
        out: dict[tuple[str, int], float] = {}
        cur = set()
        for side, price, _size, _mult in walls:
            key = (side, int(round(price)))
            cur.add(key)
            rec = self._seen.get(key)
            if rec is None or now - rec[1] > self.max_gap_s:
                rec = [now, now]
            rec[1] = now
            self._seen[key] = rec
            out[key] = now - rec[0]
        for key in [k for k, v in self._seen.items() if k not in cur and now - v[1] > self.forget_s]:
            del self._seen[key]
        return out

    def reset(self) -> None:
        self._seen.clear()


def book_walls(book: Optional[BookSnapshot], cfg: LevelsCfg) -> list[tuple[str, float, float, float]]:
    """Large resting orders: (side, price, size, size/median) with size >= book_wall_multiple * median level size."""
    if book is None or not book.valid or not book.bids or not book.asks:
        return []
    mid = book.mid
    if not mid:
        return []
    lim = mid * cfg.book_wall_max_distance_bps / 1e4
    out = []
    for side, lv in (("bid", book.bids), ("ask", book.asks)):
        lv = list(lv[:200])
        if len(lv) < 5:
            continue
        med = float(np.median([s for _, s in lv]))
        if med <= 0:
            continue
        for p, s in lv:
            if abs(p - mid) <= lim and s >= cfg.book_wall_multiple * med:
                out.append((side, float(p), float(s), float(s / med)))
    return out


def nearest_zones(zones: Sequence[Zone], ref_price: float, min_strength: float = 0.0) -> tuple[Optional[Zone], Optional[Zone]]:
    """(support, resistance) nearest to `ref_price` by zone midpoint: support = highest mid <= ref, resistance = lowest mid > ref.

    Works for the current price and for the Kalshi strike alike (zone.kind is ignored).
    """
    sup: Optional[Zone] = None
    res: Optional[Zone] = None
    for z in zones:
        if z.strength < min_strength:
            continue
        m = z.mid
        if m <= ref_price:
            if sup is None or m > sup.mid:
                sup = z
        else:
            if res is None or m < res.mid:
                res = z
    return sup, res


def _cluster(cands: list[_Cand], tol: float) -> list[list[_Cand]]:
    cands = sorted(cands, key=lambda c: c.price)
    groups: list[list[_Cand]] = []
    for c in cands:
        if groups and c.price - groups[-1][0].price <= tol:
            groups[-1].append(c)
        else:
            groups.append([c])
    return groups


def compute_zones(
    candles_by_tf: dict[int, Sequence[Candle]],
    book: Optional[BookSnapshot],
    vwap: Optional[float],
    price: float,
    now: float,
    cfg: LevelsCfg,
    atr: float,
    wall_tracker: Optional[WallTracker] = None,
    wall_offset: Optional[float] = None,
) -> list[Zone]:
    """Cluster candidate levels into zones and rank them by strength (0-100).

    strength = 100 * (0.22 touches + 0.15 recency + 0.15 rejection + 0.12 wall + 0.16 timeframe
                      + 0.08 liquidity persistence + 0.12 confluence of distinct sources)
    Returns at most ``max_zones`` zones, balanced between both sides of price. Zone ``kind`` is
    support when the zone midpoint is below `price`, else resistance.
    """
    if not cfg.enabled or not atr or atr <= 0 or not price or price <= 0:
        return []
    tol = cfg.cluster_tolerance_atr * atr
    reach = 3.0 * cfg.round_number_range_atr * atr
    cands: list[_Cand] = []
    closed_by_tf: dict[int, list[Candle]] = {}
    for tf in cfg.timeframes:
        cs = [c for c in candles_by_tf.get(tf, []) if c.closed][-cfg.volume_profile_lookback_bars :]
        if cs:
            closed_by_tf[tf] = cs
    if not closed_by_tf:
        return []  # no history: round numbers / walls alone are not meaningful without a calibrated ATR
    prime_tf = 60 if 60 in closed_by_tf else min(closed_by_tf)

    # 1) swing highs / lows (equal highs/lows emerge from clustering several swings)
    for tf, cs in closed_by_tf.items():
        for s in detect_swings(cs, SWING_N, SWING_N, tf):
            cands.append(_Cand(s.price, "swing", tf, s.ts + tf))
    # (volume-profile nodes and VWAP are Coinbase volume quantities: they never produce a price level; `vwap` is ignored)
    # 4) round numbers
    lo, hi = price - cfg.round_number_range_atr * atr, price + cfg.round_number_range_atr * atr
    for rank, step in enumerate(sorted(cfg.round_number_steps)):
        if step <= 0 or (hi - lo) / step > 80:
            continue
        for p in np.arange(math.ceil(lo / step) * step, hi + 1e-9, step):
            cands.append(_Cand(float(p), "round", 0, None, min(1.0, 0.25 + 0.2 * rank)))
    # 5) persistent Coinbase book walls, only when mapped into BRTI space by the live official-minus-Coinbase difference
    if cfg.book_wall_mode == "mapped" and wall_offset is not None and math.isfinite(wall_offset):
        walls = book_walls(book, cfg)
        persist = wall_tracker.update(walls, now) if wall_tracker is not None else {}
        for side, p, _s, mult in walls:
            cands.append(_Cand(p + wall_offset, "book_wall", 0, None, min(1.0, mult / (2.0 * cfg.book_wall_multiple)),
                               persist.get((side, int(round(p))), 0.0)))

    cands = [c for c in cands if abs(c.price - price) <= reach]
    if not cands:
        return []

    pa = to_arrays(closed_by_tf[prime_tf], prime_tf) if prime_tf is not None else None
    zones: list[Zone] = []
    pad_w = 0.05 * atr
    for g in _cluster(cands, tol):
        zlo = min(c.price for c in g) - pad_w
        zhi = max(c.price for c in g) + pad_w
        sources = sorted({c.source for c in g})
        n_swing = sum(1 for c in g if c.source == "swing")
        n_eq_group = sum(1 for c in g if c.source == "swing" and abs(c.price - g[0].price) <= 0.1 * atr)
        if n_eq_group >= 2:
            sources.append("equal_levels")
        tfs = [c.tf for c in g if c.tf > 0]
        ztf = max(tfs) if tfs else 60
        tfw = max((tf_weight(t) for t in tfs), default=0.0)
        ts_list = [c.ts for c in g if c.ts is not None]
        last_touch = max(ts_list) if ts_list else None
        rej_n, rej_mag, rej_last = 0, 0.0, None
        if pa is not None and len(pa) > 5:
            rej_n, rej_mag, rej_last = _rejections(pa, zlo, zhi, atr)
            if rej_n:
                sources.append("rejection")
            if rej_last is not None and (last_touch is None or rej_last > last_touch):
                last_touch = rej_last
        touches = n_swing + rej_n
        t_term = min(1.0, touches / 5.0)
        age = max(0.0, now - last_touch) if last_touch is not None else 0.0
        rec_term = 0.5 ** (age / cfg.recency_halflife_s) if last_touch is not None else (0.6 if "round" in sources else 0.8)
        rej_term = min(1.0, rej_mag / 1.5)
        vol_term = max([c.weight for c in g if c.source == "book_wall"], default=0.0)
        pers_term = min(1.0, max((c.persist for c in g), default=0.0) / 60.0)
        n_src = len({s for s in sources if s != "equal_levels"})
        conf_term = min(1.0, (n_src - 1) / 3.0)
        strength = 100.0 * (0.22 * t_term + 0.15 * rec_term + 0.15 * rej_term + 0.12 * vol_term
                            + 0.16 * tfw + 0.08 * pers_term + 0.12 * conf_term)
        mid = (zlo + zhi) / 2.0
        zones.append(
            Zone(kind="support" if mid < price else "resistance", low=float(zlo), high=float(zhi),
                 strength=float(min(100.0, strength)), touches=int(touches), sources=sources,
                 timeframe=int(ztf), last_touch_ts=last_touch)
        )
    return _select(zones, price, cfg.max_zones)


def _select(zones: list[Zone], price: float, max_zones: int) -> list[Zone]:
    zones = sorted(zones, key=lambda z: -z.strength)
    if len(zones) <= max_zones:
        return zones
    half = max(1, max_zones // 2)
    below = [z for z in zones if z.mid < price][:half]
    above = [z for z in zones if z.mid >= price][:half]
    chosen = {id(z) for z in below + above}
    rest = [z for z in zones if id(z) not in chosen]
    out = below + above + rest[: max_zones - len(chosen)]
    return sorted(out, key=lambda z: -z.strength)


def _rejections(a, lo: float, hi: float, atr: float) -> tuple[int, float, Optional[float]]:
    """Episodes where price touched the zone and was rejected (moved >= 0.3 ATR away on the side it came from within 4 bars).

    Returns (count, mean rejection magnitude in ATR, end time of the latest rejection).
    """
    touched = (a.high >= lo) & (a.low <= hi)
    if not touched.any():
        return 0, 0.0, None
    prev = np.concatenate(([False], touched[:-1]))
    starts = np.nonzero(touched & ~prev)[0]
    n = len(a)
    count, mags, last = 0, [], None
    for e in starts:
        if e == 0:
            continue
        came_above = a.close[e - 1] > hi
        came_below = a.close[e - 1] < lo
        if not (came_above or came_below):
            continue
        j = e
        while j + 1 < n and touched[j + 1]:
            j += 1
        nxt = slice(j, min(n, j + 5))
        if came_above:
            if a.close[e : j + 1].min() < lo:
                continue
            mag = (a.high[nxt].max() - hi) / atr
        else:
            if a.close[e : j + 1].max() > hi:
                continue
            mag = (lo - a.low[nxt].min()) / atr
        if mag >= 0.3:
            count += 1
            mags.append(float(mag))
            last = float(a.start[j] + a.interval)
    return count, (float(np.mean(mags)) if mags else 0.0), last
