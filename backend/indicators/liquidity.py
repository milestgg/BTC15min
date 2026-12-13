"""Liquidity levels (resting stops above highs / below lows) and sweep detection.

A *sweep* is price trading through an established level and reclaiming it; merely breaching a level is
never treated as confirmation. A breach that keeps closing beyond the level is a breakout (status
"failed") and not a reversal.
"""

from __future__ import annotations

from typing import Optional, Sequence

import numpy as np

from backend.core.config import LiquidityCfg
from backend.core.models import Candle, LiquidityLevel, OrderFlowState, Sweep
from backend.indicators.basic import CandleArrays, tf_weight, to_arrays
from backend.market_structure.swings import detect_swings

_STATUS_RANK = {"confirmed": 2, "pending": 1, "failed": 0}


def _group(items: list[tuple[float, float]], tol: float) -> list[list[tuple[float, float]]]:
    """Group (price, ts) pairs: a group's members are within `tol` of the group's first (lowest) price."""
    items = sorted(items)
    groups: list[list[tuple[float, float]]] = []
    for it in items:
        if groups and it[0] - groups[-1][0][0] <= tol:
            groups[-1].append(it)
        else:
            groups.append([it])
    return groups


def _swept_ts(a: CandleArrays, i0: int, price: float, side: str) -> Optional[float]:
    if i0 >= len(a):
        return None
    seg = a.high[i0:] > price if side == "buy_side" else a.low[i0:] < price
    if not seg.any():
        return None
    return float(a.start[i0 + int(seg.argmax())])


def find_liquidity_levels(
    candles_by_tf: dict[int, Sequence[Candle]], now: float, cfg: LiquidityCfg, atr: float
) -> list[LiquidityLevel]:
    """Buy-side (above swing highs / equal highs / prev 5m,15m highs) and sell-side liquidity.

    Equal highs/lows: swing points of one timeframe within ``equal_level_tolerance_atr * atr`` (>= 2
    touches, placed at the outermost price, stronger). Levels of different origin that sit within the
    same tolerance are merged into a ``cluster``. Levels swept longer than ``sweep_memory_s`` ago are
    dropped; recently swept ones are kept with ``swept=True`` (needed by `detect_sweeps`).
    """
    if not cfg.enabled or not atr or atr <= 0:
        return []
    tol = cfg.equal_level_tolerance_atr * atr
    raw: list[LiquidityLevel] = []
    for tf in cfg.timeframes:
        cs = list(candles_by_tf.get(tf, []))[-cfg.lookback_bars :]
        if len(cs) < cfg.swing_left + cfg.swing_right + 1:
            continue
        a = to_arrays(cs, tf)
        sw = detect_swings(cs, cfg.swing_left, cfg.swing_right, tf)
        tfw = tf_weight(tf)
        for kind, side, eq_kind, one_kind in (
            ("high", "buy_side", "equal_highs", "swing_high"),
            ("low", "sell_side", "equal_lows", "swing_low"),
        ):
            pts = [(s.price, s.confirmed_ts) for s in sw if s.kind == kind]
            for g in _group(pts, tol):
                n = len(g)
                prices = [p for p, _ in g]
                price = max(prices) if side == "buy_side" else min(prices)
                ts = max(t for _, t in g)
                strength = min(100.0, 25.0 + 40.0 * tfw + 15.0 * (n - 1))
                i0 = int(np.searchsorted(a.start, ts, side="left"))
                sts = _swept_ts(a, i0, price, side)
                raw.append(
                    LiquidityLevel(price=float(price), side=side, kind=eq_kind if n >= 2 else one_kind,  # type: ignore[arg-type]
                                   strength=strength, timeframe=tf, ts=float(ts), swept=sts is not None,
                                   swept_ts=sts, touches=n)
                )
    # previous completed 5m / 15m candle extremes
    for tf, label in ((300, "5m"), (900, "15m")):
        cs = list(candles_by_tf.get(tf, []))
        cl = [c for c in cs if c.closed]
        if not cl:
            continue
        prev = cl[-1]
        a = to_arrays(cs[-3:], tf)
        i0 = int(np.searchsorted(a.start, prev.start + tf, side="left"))
        for price, side, kind in ((prev.high, "buy_side", f"prev_{label}_high"), (prev.low, "sell_side", f"prev_{label}_low")):
            sts = _swept_ts(a, i0, price, side)
            raw.append(
                LiquidityLevel(price=float(price), side=side, kind=kind,  # type: ignore[arg-type]
                               strength=min(100.0, 30.0 + 30.0 * tf_weight(tf)), timeframe=tf,
                               ts=float(prev.start + tf), swept=sts is not None, swept_ts=sts)
            )
    # drop stale swept levels
    raw = [lv for lv in raw if not (lv.swept and lv.swept_ts is not None and now - lv.swept_ts > cfg.sweep_memory_s + lv.timeframe)]
    # cross-origin clusters
    out: list[LiquidityLevel] = []
    for side in ("buy_side", "sell_side"):
        side_lv = sorted((lv for lv in raw if lv.side == side), key=lambda x: x.price)
        groups: list[list[LiquidityLevel]] = []
        for lv in side_lv:
            if groups and lv.price - groups[-1][0].price <= tol:
                groups[-1].append(lv)
            else:
                groups.append([lv])
        for g in groups:
            if len(g) == 1:
                out.append(g[0])
                continue
            rep = max(g, key=lambda x: x.price) if side == "buy_side" else min(g, key=lambda x: x.price)
            kinds = {x.kind for x in g}
            out.append(
                LiquidityLevel(
                    price=rep.price, side=side, kind=rep.kind if len(kinds) == 1 else "cluster",  # type: ignore[arg-type]
                    strength=min(100.0, max(x.strength for x in g) + 10.0 * (len(g) - 1)),
                    timeframe=max(x.timeframe for x in g), ts=max(x.ts for x in g),
                    swept=rep.swept, swept_ts=rep.swept_ts, touches=sum(x.touches for x in g),
                )
            )
    out.sort(key=lambda x: -x.strength)
    return out[:80]


# --------------------------------------------------------------------------- #
# Sweeps
# --------------------------------------------------------------------------- #
def _clip01(x: float) -> float:
    return float(min(1.0, max(0.0, x)))


def flow_confirmation(of: Optional[OrderFlowState], bullish: bool) -> float:
    """0..1: is aggressive flow turning in the reversal direction (CVD slope, buy/sell share, absorption, divergence, OBI)."""
    if of is None:
        return 0.0
    d = 1.0 if bullish else -1.0
    want = "bullish" if bullish else "bearish"
    s = 0.0
    if d * of.cvd_slope > 0:
        s += 0.30
    bp = of.buy_pressure if bullish else 1.0 - of.buy_pressure
    s += 0.25 * _clip01((bp - 0.5) / 0.2)
    if of.absorption == want:
        s += 0.25
    if of.divergence == want:
        s += 0.10
    if of.obi is not None:
        s += 0.10 * _clip01(d * of.obi / 0.2)
    return _clip01(s)


def _magnitude_score(pen_atr: float, cfg: LiquidityCfg) -> float:
    lo, hi = cfg.min_sweep_atr, cfg.max_sweep_atr
    x1 = max(lo + 0.15, 0.25)
    x2 = max(x1 + 0.2, 0.6)
    xs = [lo, x1, x2, max(hi, x2 + 0.1)]
    return float(np.interp(pen_atr, xs, [0.3, 1.0, 1.0, 0.15]))


def _flow_volume(a: CandleArrays, flow: Optional[Sequence[Candle]]) -> np.ndarray:
    """Per-bar volume aligned to the (BRTI) price candles `a` by bar start time. Volume is a Coinbase FLOW quantity (BRTI has
    none): it only feeds the sweep's rel_volume confirmation, never a price. Without flow candles `a.volume` is used."""
    if flow is None:
        return a.volume
    by = {int(c.start): float(c.volume) for c in flow}
    return np.array([by.get(int(t), 0.0) for t in a.start], dtype=float)


def _eval_level(
    a: CandleArrays, tf: int, lv: LiquidityLevel, cfg: LiquidityCfg, atr: float, now: float, of: Optional[OrderFlowState],
    volume: Optional[np.ndarray] = None,
) -> Optional[Sweep]:
    bull = lv.side == "sell_side"
    P = lv.price
    n = len(a)
    i0 = int(np.searchsorted(a.start, lv.ts, side="left"))
    if i0 >= n:
        return None
    min_pen, max_pen = cfg.min_sweep_atr * atr, cfg.max_sweep_atr * atr
    breach = (a.low[i0:] < P - min_pen) if bull else (a.high[i0:] > P + min_pen)
    if not breach.any():
        return None
    b = i0 + int(breach.argmax())
    pre_close = a.close[i0:b]
    if len(pre_close) and ((pre_close < P).any() if bull else (pre_close > P).any()):
        return None  # level was already closed through earlier: stale
    fail_after = max(1, min(cfg.breakout_confirm_bars, cfg.reclaim_max_bars))
    status = "pending"
    r: Optional[int] = None
    below = 0
    end = n - 1
    for j in range(b, n):
        reclaimed = a.close[j] > P if bull else a.close[j] < P
        if reclaimed:
            r = j
            status = "confirmed" if (j - b + 1) <= cfg.reclaim_max_bars else "failed"
            end = j
            break
        if (not a.closed[j]) and j == n - 1:
            end = j
            break  # forming candle still beyond the level: undecided, do not count it
        below += 1
        end = j
        if below >= fail_after:
            status = "failed"
            break
    seg_l, seg_h = a.low[b : end + 1], a.high[b : end + 1]
    if bull:
        e = b + int(seg_l.argmin())
        extreme = float(a.low[e])
        pen = P - extreme
    else:
        e = b + int(seg_h.argmax())
        extreme = float(a.high[e])
        pen = extreme - P
    if pen > max_pen:
        status = "failed"  # too deep: a breakout, not a sweep
    resolved_ts = min(float(a.start[end] + tf), now)
    if status != "pending" and now - resolved_ts > cfg.sweep_memory_s:
        return None
    if status == "pending" and (now - float(a.start[b])) > cfg.sweep_memory_s:
        return None

    # --- quality components (each 0..1)
    rng = max(float(a.high[e] - a.low[e]), 1e-12)
    body = abs(float(a.close[e] - a.open[e]))
    wick = (min(a.open[e], a.close[e]) - a.low[e]) if bull else (a.high[e] - max(a.open[e], a.close[e]))
    wick_ratio = _clip01(float(wick) / max(body, 0.05 * rng) / 2.0)
    lo_i = max(0, b - 20)
    va = a.volume if volume is None else volume
    base = float(np.median(va[lo_i:b])) if b > lo_i else 0.0
    vol = float(va[b : end + 1].max())
    rel_vol = _clip01((vol / base - 0.8) / 1.7) if base > 0 else 0.5
    reclaim_speed = _clip01(1.0 - (r - b) / max(cfg.reclaim_max_bars, 1)) if (status == "confirmed" and r is not None) else 0.0
    comps = {
        "magnitude": _magnitude_score(pen / atr, cfg),
        "reclaim_speed": reclaim_speed,
        "wick_ratio": wick_ratio,
        "rel_volume": rel_vol,
        "orderflow": flow_confirmation(of, bull),
        "level_strength": _clip01(lv.strength / 100.0),
    }
    weights = {"magnitude": 0.20, "reclaim_speed": 0.20, "wick_ratio": 0.15, "rel_volume": 0.15, "orderflow": 0.15, "level_strength": 0.15}
    quality = 100.0 * sum(weights[k] * comps[k] for k in weights)
    if status == "failed":
        quality = 0.0
    reclaim_s = float(min(float(a.start[r] + tf), now) - a.start[b]) if (r is not None and status == "confirmed") else None
    return Sweep(
        ts=resolved_ts if status != "pending" else now,
        direction="bullish" if bull else "bearish", level_price=float(P), level_kind=lv.kind, extreme_price=extreme,
        timeframe=tf, status=status, quality=float(quality), components=comps, reclaim_s=reclaim_s,  # type: ignore[arg-type]
        level_touches=lv.touches,
    )


def detect_sweeps(
    candles_by_tf: dict[int, Sequence[Candle]],
    levels: Sequence[LiquidityLevel],
    orderflow: Optional[OrderFlowState],
    now: float,
    cfg: LiquidityCfg,
    atr: float,
    flow_candles: Optional[dict[int, Sequence[Candle]]] = None,
) -> list[Sweep]:
    """Evaluate every level on the sweep timeframes (config timeframes <= the level's timeframe).

    Bullish sweep: price trades below a sell-side level by >= min_sweep_atr*ATR (and <= max_sweep_atr*ATR) and a
    candle closes back above the level within `reclaim_max_bars` bars of the sweep candle (the sweep candle is
    bar 1) => "confirmed". Still below and inside the window => "pending". `breakout_confirm_bars` closes
    beyond the level (or a too-deep / too-late move) => "failed" (a breakout, quality 0). Bearish is the mirror.
    The forming candle counts for reclaim (live price) but never towards a failure. For each level the best
    evaluation across timeframes is kept; sweeps older than `sweep_memory_s` are dropped.
    """
    if not cfg.enabled or not atr or atr <= 0 or not levels:
        return []
    arrays: dict[int, CandleArrays] = {}
    volumes: dict[int, np.ndarray] = {}
    for tf in cfg.timeframes:
        cs = list(candles_by_tf.get(tf, []))
        if len(cs) >= 3:
            arrays[tf] = to_arrays(cs[-(cfg.lookback_bars + 30):], tf)
            volumes[tf] = _flow_volume(arrays[tf], None if flow_candles is None else flow_candles.get(tf, []))
    if not arrays:
        return []
    best: dict[tuple[float, str], Sweep] = {}
    for lv in levels:
        if lv.side not in ("buy_side", "sell_side"):
            continue
        tfs = [t for t in arrays if t <= lv.timeframe] or ([lv.timeframe] if lv.timeframe in arrays else [])
        for tf in tfs:
            sw = _eval_level(arrays[tf], tf, lv, cfg, atr, now, orderflow, volumes[tf])
            if sw is None:
                continue
            key = (round(lv.price, 2), lv.side)
            cur = best.get(key)
            if cur is None or (_STATUS_RANK[sw.status], sw.quality) > (_STATUS_RANK[cur.status], cur.quality):
                best[key] = sw
    out = sorted(best.values(), key=lambda s: (-s.ts, -s.quality))
    return out[:12]
