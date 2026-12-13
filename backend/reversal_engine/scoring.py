"""Reversal confluence scoring.

The score is a transparent heuristic confluence score (sum of capped factor points minus penalties).
It is NOT a probability of reversal.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

import numpy as np

from backend.core.config import ReversalCfg
from backend.core.models import (
    FVG, Bias, FactorContribution, IndicatorState, LiquidityLevel, OrderFlowState, Penalty,
    ReversalScore, StructureState, Sweep, Zone,
)
from backend.indicators.basic import tf_weight
from backend.market_structure.structure import recent_event

FACTORS = ["sweep", "sr", "structure", "orderflow", "volume_absorption", "fvg", "momentum"]
SWEEP_PENDING_CAP = 0.40
STRUCT_EVENT_BARS = 10


@dataclass
class TfSeries:
    """Arrays for one timeframe (oldest -> newest, forming candle last). Indicator arrays hold NaN where undefined."""

    close: np.ndarray
    high: np.ndarray
    low: np.ndarray
    rsi: np.ndarray
    ema_fast: np.ndarray
    ema_slow: np.ndarray


@dataclass
class ReversalContext:
    """Everything the scorer needs (built by `Analyzer`; tests can construct it directly)."""

    now: float
    price: float
    atr: float  # ATR on 60 s candles (USD) used for distance scaling
    data_ok: bool = True
    stale_reasons: list[str] = field(default_factory=list)
    indicators: dict[int, IndicatorState] = field(default_factory=dict)
    series: dict[int, TfSeries] = field(default_factory=dict)
    zones: list[Zone] = field(default_factory=list)
    liquidity_levels: list[LiquidityLevel] = field(default_factory=list)
    sweeps: list[Sweep] = field(default_factory=list)
    fvgs: list[FVG] = field(default_factory=list)
    structure: dict[int, StructureState] = field(default_factory=dict)
    orderflow: OrderFlowState = field(default_factory=OrderFlowState)
    context_tfs: list[int] = field(default_factory=lambda: [300, 900])
    confirm_tfs: list[int] = field(default_factory=lambda: [15, 60])
    zone_proximity_atr: float = 0.5
    sweep_memory_s: float = 600.0
    slope_window_s: float = 60.0  # OrderFlowCfg.cvd_slope_window_s (aggressive volumes are measured over it)
    recent_low: Optional[float] = None  # lowest low of the last ~10 minutes (incl. forming candle)
    recent_high: Optional[float] = None


def classify(score: float) -> str:
    """0-39 Weak, 40-59 Developing, 60-74 Moderate, 75-89 Strong, 90-100 Very strong."""
    if score >= 90:
        return "Very strong"
    if score >= 75:
        return "Strong"
    if score >= 60:
        return "Moderate"
    if score >= 40:
        return "Developing"
    return "Weak"


def _c01(x: float) -> float:
    return float(min(1.0, max(0.0, x)))


def _px(x: float) -> str:
    return f"{x:,.0f}"


def _usd(x: float) -> str:
    return f"${x:,.0f}" if abs(x) >= 10 else f"${x:,.1f}"


def _kind_label(kind: str, touches: int) -> str:
    base = kind.replace("_", " ")
    if kind.startswith("equal"):
        return f"{base}, {max(touches, 2)} touches"
    return base


# --------------------------------------------------------------------------- #
# Factors. Each returns (points in [0, weight], reasons)
# --------------------------------------------------------------------------- #
def _best_sweep(d: int, ctx: ReversalContext) -> tuple[Optional[Sweep], list[Sweep]]:
    want = "bullish" if d > 0 else "bearish"
    mine = [s for s in ctx.sweeps if s.direction == want and ctx.now - s.ts <= ctx.sweep_memory_s * 1.5 + s.timeframe]

    def fresh(s: Sweep) -> float:
        return 1.0 - 0.4 * _c01((ctx.now - s.ts) / max(ctx.sweep_memory_s, 1.0))

    conf = [s for s in mine if s.status == "confirmed"]
    if conf:
        return max(conf, key=lambda s: s.quality * fresh(s)), mine
    pend = [s for s in mine if s.status == "pending"]
    if pend:
        return max(pend, key=lambda s: s.quality), mine
    return None, mine


def _f_sweep(d: int, ctx: ReversalContext, w: float) -> tuple[float, list[str]]:
    best, mine = _best_sweep(d, ctx)
    side = "Sell-side" if d > 0 else "Buy-side"
    if best is None:
        failed = [s for s in mine if s.status == "failed"]
        if failed:
            f = failed[0]
            return 0.0, [f"{side} liquidity at {_px(f.level_price)} was breached but price kept closing beyond it - a breakout, not a reversal"]
        return 0.0, [f"No {'bullish' if d > 0 else 'bearish'} liquidity sweep in the last {int(ctx.sweep_memory_s)}s"]
    pen = abs(best.extreme_price - best.level_price)
    desc = f"{side} liquidity at {_px(best.level_price)} ({_kind_label(best.level_kind, best.level_touches)}) swept by {_usd(pen)}"
    fresh = 1.0 - 0.4 * _c01((ctx.now - best.ts) / max(ctx.sweep_memory_s, 1.0))
    if best.status == "confirmed":
        pts = w * _c01(best.quality / 100.0) * fresh
        rs = f"{best.reclaim_s:.0f}s" if best.reclaim_s is not None else "n/a"
        return pts, [f"{desc} and reclaimed in {rs} ({best.timeframe}s chart, quality {best.quality:.0f}/100)"]
    pts = min(w * SWEEP_PENDING_CAP, w * _c01(best.quality / 100.0))
    return pts, [f"{desc} but not yet reclaimed (pending, quality {best.quality:.0f}/100; capped at {int(SWEEP_PENDING_CAP * 100)}% of weight)"]


def _f_sr(d: int, ctx: ReversalContext, w: float) -> tuple[float, list[str]]:
    atr = ctx.atr
    prox = ctx.zone_proximity_atr * atr
    best, best_v, where = None, 0.0, ""
    for z in ctx.zones:
        if d > 0:
            if z.mid > ctx.price:
                continue
            dist = ctx.price - z.high
            if ctx.price < z.low - 0.3 * atr:
                continue
        else:
            if z.mid < ctx.price:
                continue
            dist = z.low - ctx.price
            if ctx.price > z.high + 0.3 * atr:
                continue
        if dist <= 0:
            pf = 1.0 if (z.low <= ctx.price <= z.high) else 0.6
        else:
            pf = 1.0 - _c01(dist / prox) if prox > 0 else 0.0
        v = z.strength / 100.0 * pf
        if v > best_v:
            best, best_v = z, v
            if z.low <= ctx.price <= z.high:
                where = "inside"
            elif dist <= 0:
                where = f"{abs(dist) / atr:.2f} ATR {'below' if d > 0 else 'above'}"
            else:
                where = f"{dist / atr:.2f} ATR {'above' if d > 0 else 'below'}"
    kind = "support" if d > 0 else "resistance"
    if best is None or best_v <= 0:
        return 0.0, [f"No strong {kind} zone at price within {ctx.zone_proximity_atr:g} ATR"]
    z = best
    src = ", ".join(z.sources[:4])
    return w * best_v, [f"Price {where} {kind} {_px(z.low)}-{_px(z.high)} (strength {z.strength:.0f}; {src}; {z.touches} touches)"]


def _f_structure(d: int, ctx: ReversalContext, w: float) -> tuple[float, list[str]]:
    want = "bullish" if d > 0 else "bearish"
    scores: list[tuple[float, list[str]]] = []
    for tf in ctx.confirm_tfs:
        st = ctx.structure.get(tf)
        if st is None:
            continue
        s, rs = 0.0, []
        ch = recent_event(st, want, ctx.now, STRUCT_EVENT_BARS, ("CHoCH",))
        bos = recent_event(st, want, ctx.now, STRUCT_EVENT_BARS, ("BOS",))
        if ch is not None:
            age = max(0.0, ctx.now - (ch.ts + tf)) / tf
            s += 0.55 * (1.0 - 0.5 * age / STRUCT_EVENT_BARS)
            rs.append(f"{tf}s CHoCH {want} through {_px(ch.price)} ({age:.0f} bars ago)")
        elif bos is not None:
            age = max(0.0, ctx.now - (bos.ts + tf)) / tf
            s += 0.35 * (1.0 - 0.5 * age / STRUCT_EVENT_BARS)
            rs.append(f"{tf}s BOS {want} through {_px(bos.price)} ({age:.0f} bars ago)")
        lows = [x for x in st.swings if x.kind == ("low" if d > 0 else "high")]
        if len(lows) >= 2:
            last, prev = lows[-1], lows[-2]
            if d > 0 and last.label == "HL" and prev.label == "LL":
                s += 0.25
                rs.append(f"{tf}s higher low {_px(last.price)} after lower low {_px(prev.price)}")
            if d < 0 and last.label == "LH" and prev.label == "HH":
                s += 0.25
                rs.append(f"{tf}s lower high {_px(last.price)} after higher high {_px(prev.price)}")
        if st.trend == want:
            s += 0.15
            rs.append(f"{tf}s trend {want}")
        if s > 0:
            scores.append((min(1.0, s) * (0.6 + 0.4 * tf_weight(tf)), rs))
    for tf in ctx.context_tfs:
        st = ctx.structure.get(tf)
        if st is not None and st.trend == want:
            scores.append((0.15, [f"{tf}s context trend {want}"]))
    if not scores:
        return 0.0, [f"No {want} structure shift (CHoCH/BOS/higher-low) on {', '.join(str(t) for t in ctx.confirm_tfs)}s charts"]
    scores.sort(key=lambda x: -x[0])
    total = scores[0][0] + 0.2 * sum(s for s, _ in scores[1:3])
    reasons = [r for _, rs in scores[:3] for r in rs]
    return w * _c01(total), reasons


def _f_orderflow(d: int, ctx: ReversalContext, w: float) -> tuple[float, list[str]]:
    of = ctx.orderflow
    want = "bullish" if d > 0 else "bearish"
    total, reasons = 0.0, []
    if of.obi is not None:
        t = _c01(d * of.obi / 0.25)
        total += 0.25 * t
        if t > 0:
            reasons.append(f"Order book imbalance {of.obi:+.2f} ({'bid' if d > 0 else 'ask'}-heavy)")
    per_min = (of.aggressive_buy_vol + of.aggressive_sell_vol) / max(ctx.slope_window_s / 60.0, 1e-9)
    scale = 0.4 * per_min if per_min > 0 else 0.0
    if scale > 0:
        aligned = _c01(d * of.cvd_slope / scale)
        improving = _c01(d * (of.cvd_slope - of.cvd_slope_prev) / scale)
        total += 0.30 * (0.5 * aligned + 0.5 * improving)
        if aligned > 0 or improving > 0:
            reasons.append(f"CVD slope {of.cvd_slope:+.2f} BTC/min vs {of.cvd_slope_prev:+.2f} before ({'improving' if improving > 0 else 'aligned'})")
    opp, opp_prev = (of.aggressive_sell_vol, of.aggressive_sell_vol_prev) if d > 0 else (of.aggressive_buy_vol, of.aggressive_buy_vol_prev)
    dec = _c01((opp_prev - opp) / opp_prev) if opp_prev > 0 else 0.0
    bp = of.buy_pressure if d > 0 else 1.0 - of.buy_pressure
    flow = 0.5 * dec + 0.5 * _c01((bp - 0.5) / 0.2)
    total += 0.20 * flow
    if dec > 0:
        reasons.append(f"Aggressive {'selling' if d > 0 else 'buying'} down {dec * 100:.0f}% vs the prior window ({opp:.2f} vs {opp_prev:.2f} BTC)")
    if bp > 0.6:
        reasons.append(f"Aggressive {'buy' if d > 0 else 'sell'} share {bp * 100:.0f}%")
    if of.divergence == want:
        total += 0.25
        reasons.append(f"{want.capitalize()} CVD divergence (price {'lower low' if d > 0 else 'higher high'}, CVD {'higher low' if d > 0 else 'lower high'})")
    if not reasons:
        reasons.append("Order flow not confirming the reversal")
    return w * _c01(total), reasons


def _f_volume(d: int, ctx: ReversalContext, w: float) -> tuple[float, list[str]]:
    of = ctx.orderflow
    want = "bullish" if d > 0 else "bearish"
    total, reasons = 0.0, []
    if of.absorption == want:
        total += 0.6
        reasons.append(f"{'Selling' if d > 0 else 'Buying'} absorbed: heavy aggressive {'sell' if d > 0 else 'buy'} volume with price holding")
    if of.volume_spike:
        ext = ctx.recent_low if d > 0 else ctx.recent_high
        at_ext = ext is not None and ctx.atr > 0 and abs(ctx.price - ext) <= 0.75 * ctx.atr
        vz = of.volume_z if of.volume_z is not None else 0.0
        if at_ext:
            total += 0.3
            reasons.append(f"Volume spike (z {vz:.1f}) at the {'low' if d > 0 else 'high'} {_px(ext)}")  # type: ignore[arg-type]
        else:
            total += 0.15
            reasons.append(f"Volume spike (z {vz:.1f}) away from the extreme")
    if of.rel_volume is not None and of.rel_volume >= 2.0:
        total += 0.1
        reasons.append(f"Relative volume {of.rel_volume:.1f}x baseline")
    if not reasons:
        reasons.append("No volume spike or absorption")
    return w * _c01(total), reasons


def _f_fvg(d: int, ctx: ReversalContext, w: float) -> tuple[float, list[str]]:
    atr = ctx.atr
    tgt_dir = "bearish" if d > 0 else "bullish"  # imbalance left behind by the prior move, to be filled
    react_dir = "bullish" if d > 0 else "bearish"
    tgt, tgt_v = None, 0.0
    rea, rea_v = None, 0.0
    for g in ctx.fvgs:
        if not g.active:
            continue
        if g.direction == tgt_dir and ((d > 0 and g.bottom > ctx.price) or (d < 0 and g.top < ctx.price)) and g.fill_pct < 50:
            dist = (g.bottom - ctx.price) if d > 0 else (ctx.price - g.top)
            v = (1.0 - _c01(dist / (6.0 * atr))) * (0.6 + 0.4 * tf_weight(g.timeframe)) * (1.0 - g.fill_pct / 100.0) if atr > 0 else 0.0
            if v > tgt_v:
                tgt, tgt_v = g, v
        if g.direction == react_dir and g.fill_pct >= 10:
            if d > 0:
                ok = ctx.price > g.bottom and ctx.price - g.top <= atr
            else:
                ok = ctx.price < g.top and g.bottom - ctx.price <= atr
            if ok:
                v = _c01(0.5 + g.fill_pct / 200.0) * (0.6 + 0.4 * tf_weight(g.timeframe))
                if v > rea_v:
                    rea, rea_v = g, v
    reasons = []
    total = max(tgt_v, rea_v) + 0.25 * min(tgt_v, rea_v)
    if rea is not None:
        reasons.append(f"Reacting from {rea.direction} FVG {_px(rea.bottom)}-{_px(rea.top)} ({rea.timeframe}s, {rea.fill_pct:.0f}% filled)")
    if tgt is not None:
        dist = (tgt.bottom - ctx.price) if d > 0 else (ctx.price - tgt.top)
        reasons.append(f"Unfilled {tgt.direction} FVG {_px(tgt.bottom)}-{_px(tgt.top)} ({tgt.timeframe}s) {dist / atr:.1f} ATR {'above' if d > 0 else 'below'} acts as a draw")
    if not reasons:
        reasons.append("No unfilled FVG target or FVG reaction in the reversal direction")
    return w * _c01(total), reasons


def _momentum_tf(d: int, s: TfSeries, tf: int, rsi_os: float, rsi_ob: float) -> tuple[float, list[str]]:
    n = len(s.close)
    if n < 26 or len(s.rsi) != n:
        return 0.0, []
    r = s.rsi
    sc, rs = 0.0, []
    seg = r[-10:]
    if np.isfinite(seg).any():
        r_last = float(r[-1]) if np.isfinite(r[-1]) else None
        if d > 0:
            ext = float(np.nanmin(seg))
            if ext <= rsi_os and r_last is not None:
                turning = r_last > ext + 2.0
                sc += 0.4 if turning else 0.25
                rs.append(f"RSI({tf}s) reached {ext:.0f} (oversold <= {rsi_os:.0f}){' and is turning up' if turning else ''}")
        else:
            ext = float(np.nanmax(seg))
            if ext >= rsi_ob and r_last is not None:
                turning = r_last < ext - 2.0
                sc += 0.4 if turning else 0.25
                rs.append(f"RSI({tf}s) reached {ext:.0f} (overbought >= {rsi_ob:.0f}){' and is turning down' if turning else ''}")
    # divergence: recent 10 bars vs the 15 before
    pr_l, pr_h = s.low, s.high
    if d > 0:
        iR = n - 10 + int(np.argmin(pr_l[-10:]))
        iP = n - 25 + int(np.argmin(pr_l[-25:-10]))
        if pr_l[iR] < pr_l[iP] and np.isfinite(r[iR]) and np.isfinite(r[iP]) and r[iR] > r[iP] + 2.0:
            sc += 0.35
            rs.append(f"Bullish RSI({tf}s) divergence: price lower low, RSI {r[iP]:.0f} -> {r[iR]:.0f}")
    else:
        iR = n - 10 + int(np.argmax(pr_h[-10:]))
        iP = n - 25 + int(np.argmax(pr_h[-25:-10]))
        if pr_h[iR] > pr_h[iP] and np.isfinite(r[iR]) and np.isfinite(r[iP]) and r[iR] < r[iP] - 2.0:
            sc += 0.35
            rs.append(f"Bearish RSI({tf}s) divergence: price higher high, RSI {r[iP]:.0f} -> {r[iR]:.0f}")
    ef, es = s.ema_fast, s.ema_slow
    gap = ef - es
    if np.isfinite(gap[-3:]).all() and np.isfinite(ef[-3:]).all():
        up = ef[-1] > ef[-2] and gap[-1] > gap[-2] > gap[-3]
        dn = ef[-1] < ef[-2] and gap[-1] < gap[-2] < gap[-3]
        if (d > 0 and up) or (d < 0 and dn):
            sc += 0.25
            rs.append(f"EMA9 curling {'up' if d > 0 else 'down'} vs EMA21 on {tf}s (gap {gap[-3]:+.1f} -> {gap[-1]:+.1f})")
            if (d > 0 and gap[-1] > 0 >= gap[-3]) or (d < 0 and gap[-1] < 0 <= gap[-3]):
                sc += 0.1
                rs.append(f"EMA9/EMA21 cross {'up' if d > 0 else 'down'} on {tf}s")
    return min(1.0, sc), rs


def _f_momentum(d: int, ctx: ReversalContext, w: float, cfg: ReversalCfg) -> tuple[float, list[str]]:
    best, best_rs = 0.0, []
    for tf in ctx.confirm_tfs:
        s = ctx.series.get(tf)
        if s is None:
            continue
        v, rs = _momentum_tf(d, s, tf, cfg.rsi_oversold, cfg.rsi_overbought)
        v *= 0.7 + 0.3 * tf_weight(tf)
        if v > best:
            best, best_rs = v, rs
    if not best_rs:
        return 0.0, ["No RSI exhaustion/divergence or EMA9/21 curl"]
    return w * _c01(best), best_rs


# --------------------------------------------------------------------------- #
# Penalties (severity 0..1 -> points = max * severity)
# --------------------------------------------------------------------------- #
def _pen_opposing_momentum(d: int, ctx: ReversalContext) -> tuple[float, str]:
    best, why = 0.0, ""
    for tf in ctx.context_tfs:
        s, ind = ctx.series.get(tf), ctx.indicators.get(tf)
        if s is None or ind is None or not ind.atr or len(s.close) < 6:
            continue
        ef, es = s.ema_fast[-1], s.ema_slow[-1]
        t1 = _c01(-d * (ef - es) / (0.75 * ind.atr)) if np.isfinite(ef) and np.isfinite(es) else 0.0
        move = float(s.close[-1] - s.close[-4])
        t2 = _c01(-d * move / (2.0 * ind.atr))
        sev = 0.5 * t1 + 0.5 * t2
        if sev > best:
            best, why = sev, f"{tf}s momentum against the reversal (EMA9-EMA21 {ef - es:+.1f}, 3-bar move {move:+.1f})"
    return (best if best >= 0.25 else 0.0), why


def _pen_nearby_level(d: int, ctx: ReversalContext) -> tuple[float, str]:
    atr = ctx.atr
    best, why = 0.0, ""
    for z in ctx.zones:
        if z.strength < 40:
            continue
        if d > 0:
            if z.mid <= ctx.price:
                continue
            dist = z.low - ctx.price
            if ctx.price > z.high:
                continue
        else:
            if z.mid >= ctx.price:
                continue
            dist = ctx.price - z.high
            if ctx.price < z.low:
                continue
        if dist > 0.5 * atr:
            continue
        sev = _c01(z.strength / 80.0) * (1.0 - 0.5 * max(dist, 0.0) / (0.5 * atr))
        if sev > best:
            best = sev
            why = f"Strong {'resistance' if d > 0 else 'support'} {_px(z.low)}-{_px(z.high)} (strength {z.strength:.0f}) only {max(dist, 0) / atr:.2f} ATR away"
    return best, why


def _pen_conflicting(d: int, ctx: ReversalContext) -> tuple[float, str]:
    want = "bullish" if d > 0 else "bearish"
    opp = "bearish" if d > 0 else "bullish"
    avail = [tf for tf in ctx.context_tfs if tf in ctx.structure]
    if not avail:
        return 0.0, ""
    n_opp = [tf for tf in avail if ctx.structure[tf].trend == opp]
    frac = len(n_opp) / len(avail)
    if frac < 0.5:
        return 0.0, ""
    flipped = False
    for tf in ctx.confirm_tfs:
        st = ctx.structure.get(tf)
        if st is None:
            continue
        if st.trend == want or recent_event(st, want, ctx.now, STRUCT_EVENT_BARS, ("CHoCH",)) is not None:
            flipped = True
    if flipped:
        return 0.0, ""
    return (1.0 if frac >= 1.0 else 0.5), f"Context timeframes {', '.join(str(t) for t in n_opp)}s trend {opp}; confirm timeframes have not flipped"


# --------------------------------------------------------------------------- #
# Main entry
# --------------------------------------------------------------------------- #
def _apply_caps(factors: dict[str, FactorContribution], cfg: ReversalCfg) -> None:
    for grp in cfg.correlation_groups:
        names = [n for n in grp.get("factors", []) if n in factors and factors[n].enabled]
        cap = float(grp.get("cap", 0))
        tot = sum(factors[n].points for n in names)
        if cap >= 0 and tot > cap:
            scale = cap / tot
            for n in names:
                f = factors[n]
                if f.points > 0:
                    f.points *= scale
                    f.reasons.append(f"Capped: {' + '.join(names)} limited to {cap:g} combined points (scaled x{scale:.2f})")


def _thesis(direction: Bias, score: float, cls: str, factors: list[FactorContribution], data_ok: bool, stale: list[str]) -> str:
    name = direction
    if not data_ok:
        return f"No {name} reversal score: data stale ({'; '.join(stale) or 'unknown'})."
    top = sorted((f for f in factors if f.points > 0.5 and f.reasons), key=lambda f: -f.points)[:3]
    if not top:
        return f"No actionable {name} reversal: confluence is {cls.lower()} ({score:.0f}/100) with no supporting factors."
    parts = "; ".join(f.reasons[0].rstrip(".") for f in top)
    return f"{name.capitalize()} reversal confluence {cls.lower()} ({score:.0f}/100): {parts}."


def score_reversal(direction: Bias, ctx: ReversalContext, cfg: ReversalCfg) -> ReversalScore:
    d = 1 if direction == "bullish" else -1
    fns = {
        "sweep": lambda w: _f_sweep(d, ctx, w),
        "sr": lambda w: _f_sr(d, ctx, w),
        "structure": lambda w: _f_structure(d, ctx, w),
        "orderflow": lambda w: _f_orderflow(d, ctx, w),
        "volume_absorption": lambda w: _f_volume(d, ctx, w),
        "fvg": lambda w: _f_fvg(d, ctx, w),
        "momentum": lambda w: _f_momentum(d, ctx, w, cfg),
    }
    factors: dict[str, FactorContribution] = {}
    for name in FACTORS:
        w = float(cfg.weights.get(name, 0.0))
        if not cfg.enabled.get(name, True):
            factors[name] = FactorContribution(name, 0.0, w, enabled=False, reasons=["Factor disabled"])
            continue
        try:
            pts, reasons = fns[name](w)
        except Exception as e:  # pragma: no cover - defensive: a broken factor must not kill the score
            pts, reasons = 0.0, [f"Factor error: {type(e).__name__}"]
        factors[name] = FactorContribution(name, float(min(max(pts, 0.0), w)), w, True, reasons)
    _apply_caps(factors, cfg)
    flist = [factors[n] for n in FACTORS]
    raw = float(sum(f.points for f in flist))

    penalties: list[Penalty] = []
    pmax = cfg.penalties

    def add(name: str, sev: float, reason: str) -> None:
        mx = float(pmax.get(name, 0.0))
        if mx > 0 and sev > 0:
            penalties.append(Penalty(name, float(mx * min(sev, 1.0)), reason))

    if not ctx.data_ok:
        penalties.append(Penalty("stale_data", float(pmax.get("stale_data", 100.0)), "Stale/invalid data: " + ("; ".join(ctx.stale_reasons) or "unspecified")))
    else:
        sev, why = _pen_opposing_momentum(d, ctx)
        add("opposing_momentum", sev, why)
        best, _ = _best_sweep(d, ctx)
        if best is not None and best.status == "pending" and cfg.enabled.get("sweep", True):
            add("unconfirmed_sweep", 0.5 + 0.5 * best.quality / 100.0, f"Best sweep of {_px(best.level_price)} is still pending (not reclaimed)")
        sev, why = _pen_nearby_level(d, ctx)
        add("nearby_opposing_level", sev, why)
        vz = ctx.orderflow.volume_z
        if vz is not None and vz < cfg.low_volume_z:
            add("low_volume", min(1.0, 0.4 + 0.6 * (cfg.low_volume_z - vz) / 1.5), f"Volume z {vz:.1f} below {cfg.low_volume_z:g}")
        sev, why = _pen_conflicting(d, ctx)
        add("conflicting_timeframes", sev, why)

    score = 0.0 if not ctx.data_ok else float(min(100.0, max(0.0, raw - sum(p.points for p in penalties))))
    cls = classify(score)
    return ReversalScore(
        direction=direction, score=score, raw_score=min(100.0, raw), classification=cls,
        factors=flist, penalties=penalties, thesis=_thesis(direction, score, cls, flist, ctx.data_ok, ctx.stale_reasons),
    )
