"""Analysis entry point called by the engine every tick.

PRICE SPACE: `candles_by_tf` and `price` are OFFICIAL BRTI (candles built from raw per-second CF Benchmarks prints, price = the
live official print). Every price-based result (ATR/RSI/EMA, swings and structure, liquidity levels and sweeps, S/R zones, FVGs,
targets) is computed on them, with no basis shift. Coinbase data (`trades`, `book`, `flow_candles` volumes) is FLOW only: it feeds
scores/confirmations (CVD, aggressor imbalance, book imbalance, volume spikes) and never produces a price level."""

from __future__ import annotations

import logging
import math
from typing import Optional, Sequence

import numpy as np

from backend.core.config import Settings
from backend.core.models import (
    FVG, AnalysisSnapshot, Candle, IndicatorState, LiquidityLevel, OrderFlowState, Trade, Zone, BookSnapshot,
)
from backend.indicators import basic
from backend.indicators.fvg import detect_fvgs
from backend.indicators.levels import MIN_STRENGTH_FOR_NEAREST, WallTracker, compute_zones, nearest_zones
from backend.indicators.liquidity import detect_sweeps, find_liquidity_levels
from backend.indicators.orderflow import compute_orderflow
from backend.market_structure.structure import analyze_structure
from backend.reversal_engine.scoring import ReversalContext, TfSeries, score_reversal

log = logging.getLogger(__name__)

SERIES_BARS = 300
FALLBACK_ATR_BPS = 3.0  # price * 3 bps when nothing else is available


class Analyzer:
    """Stateless apart from two light caches (previous order-flow state, wall persistence)."""

    def __init__(self, settings: Settings):
        self.settings = settings
        self._prev_of: Optional[OrderFlowState] = None
        self._walls = WallTracker()

    def reset(self) -> None:
        self._prev_of = None
        self._walls.reset()

    # ------------------------------------------------------------------ #
    def run(
        self,
        candles_by_tf: dict[int, list[Candle]],
        trades: Sequence[Trade],
        book: Optional[BookSnapshot],
        price: float,
        now: float,
        data_ok: bool,
        stale_reasons: list[str],
        strike: Optional[float] = None,
        flow_candles: Optional[dict[int, list[Candle]]] = None,
        wall_offset: Optional[float] = None,
    ) -> AnalysisSnapshot:
        """`flow_candles`: Coinbase candles (volume source for volume z / relative volume); defaults to `candles_by_tf`.
        `wall_offset`: live (official BRTI - Coinbase mid) difference, used only when levels.book_wall_mode == "mapped"."""
        try:
            return self._run(candles_by_tf, trades, book, price, now, data_ok, stale_reasons, strike, flow_candles, wall_offset)
        except Exception:  # never raise into the engine loop
            log.exception("Analyzer.run failed")
            return self._fallback(price, now, data_ok, stale_reasons)

    # ------------------------------------------------------------------ #
    def _fallback(self, price: float, now: float, data_ok: bool, stale_reasons: list[str]) -> AnalysisSnapshot:
        ctx = ReversalContext(now=now, price=price or 0.0, atr=max((price or 0.0) * FALLBACK_ATR_BPS / 1e4, 1e-9),
                              data_ok=False, stale_reasons=list(stale_reasons) + ["analysis error"])
        rc = self.settings.reversal
        return AnalysisSnapshot(ts=now, price=price or 0.0, regime="range",
                                bullish=score_reversal("bullish", ctx, rc), bearish=score_reversal("bearish", ctx, rc))

    def _indicator_state(
        self, tf: int, cs: list[Candle], now: float, flow: Optional[list[Candle]] = None
    ) -> tuple[IndicatorState, Optional[TfSeries], np.ndarray]:
        icfg = self.settings.indicators
        st = IndicatorState(timeframe=tf)
        tail = cs[-SERIES_BARS:]
        a = basic.to_arrays(tail, tf)
        n = len(a)
        if n == 0:
            return st, None, np.empty(0)
        closed_n = int(a.closed.sum())
        # ATR / volume z / vol use closed candles only
        if closed_n:
            ca = basic.CandleArrays(*(getattr(a, f)[a.closed] for f in ("start", "open", "high", "low", "close", "volume", "buy", "sell", "closed")), tf)
            atr_arr = basic.atr(ca.high, ca.low, ca.close, icfg.atr_period)
            st.atr = basic.last_finite(atr_arr)
            # volume is Coinbase flow data (BRTI has none): z-score of the Coinbase bar volumes of the same timeframe
            fc = [c for c in (flow if flow is not None else tail) if c.closed][-SERIES_BARS:]
            vz = basic.zscore(np.array([c.volume for c in fc], dtype=float), icfg.volume_z_window)
            st.volume_z = basic.last_finite(vz)
            rv = basic.realized_vol(ca.close, tf, icfg.realized_vol_window)
            st.realized_vol_annual = rv if math.isfinite(rv) else None
        rsi = basic.rsi(a.close, icfg.rsi_period)
        ef = basic.ema(a.close, icfg.ema_fast)
        es = basic.ema(a.close, icfg.ema_slow)
        st.rsi, st.ema9, st.ema21 = basic.last_finite(rsi), basic.last_finite(ef), basic.last_finite(es)
        st.vwap = None  # VWAP is a Coinbase volume-weighted price: never shown as / used for a BRTI price level
        series = TfSeries(close=a.close, high=a.high, low=a.low, rsi=rsi, ema_fast=ef, ema_slow=es)
        return st, series, a.close

    def _scaling_atr(self, ind: dict[int, IndicatorState], candles_by_tf: dict[int, list[Candle]], price: float) -> float:
        s60 = ind.get(60)
        if s60 is not None and s60.atr and s60.atr > 0:
            return float(s60.atr)
        s15 = ind.get(15)
        if s15 is not None and s15.atr and s15.atr > 0:
            return float(s15.atr * 2.0)  # sqrt(60/15)
        for tf in sorted(candles_by_tf):
            cs = [c for c in candles_by_tf[tf] if c.closed][-30:]
            if len(cs) >= 5:
                rng = float(np.mean([c.high - c.low for c in cs]))
                if rng > 0:
                    return rng * math.sqrt(60.0 / tf)
        return max(price * FALLBACK_ATR_BPS / 1e4, 1e-6)

    # ------------------------------------------------------------------ #
    def _run(self, candles_by_tf, trades, book, price, now, data_ok, stale_reasons, strike, flow_candles=None, wall_offset=None) -> AnalysisSnapshot:
        s = self.settings
        flow = flow_candles if flow_candles is not None else candles_by_tf
        if not price or price <= 0:
            for tf in sorted(candles_by_tf):
                if candles_by_tf[tf]:
                    price = candles_by_tf[tf][-1].close
                    break
        price = float(price or 0.0)
        snap = AnalysisSnapshot(ts=now, price=price, regime="range")
        need = set(s.indicators.timeframes) | set(s.structure.context_timeframes) | set(s.structure.confirm_timeframes) | {60}
        series: dict[int, TfSeries] = {}
        closes: dict[int, np.ndarray] = {}
        indic_all: dict[int, IndicatorState] = {}
        for tf in sorted(need):
            cs = candles_by_tf.get(tf) or []
            if not cs:
                continue
            st, ser, cl = self._indicator_state(tf, cs, now, flow.get(tf))
            indic_all[tf] = st
            if ser is not None:
                series[tf] = ser
                closes[tf] = cl
        snap.indicators = {tf: st for tf, st in indic_all.items() if tf in set(s.indicators.timeframes)}
        atr = self._scaling_atr(indic_all, candles_by_tf, price)

        # --- order flow
        of = compute_orderflow(trades, book, flow.get(1, []), flow.get(60, []), now, s.orderflow, atr, self._prev_of)
        self._prev_of = of
        snap.orderflow = of

        # --- zones / liquidity / sweeps / fvgs
        zone_tfs = {tf: candles_by_tf[tf] for tf in s.levels.timeframes if tf in candles_by_tf}
        snap.zones = compute_zones(zone_tfs, book, None, price, now, s.levels, atr, self._walls, wall_offset)
        snap.liquidity_levels = find_liquidity_levels(candles_by_tf, now, s.liquidity, atr)
        snap.sweeps = detect_sweeps(candles_by_tf, snap.liquidity_levels, of, now, s.liquidity, atr, flow_candles)
        fvgs: list[FVG] = []
        if s.fvg.enabled:
            for tf in s.fvg.timeframes:
                if candles_by_tf.get(tf):
                    fvgs += detect_fvgs(candles_by_tf[tf], tf, price, s.fvg, atr)
        fvgs.sort(key=lambda g: abs(g.distance))
        snap.fvgs = fvgs

        # --- structure
        for tf in list(s.structure.context_timeframes) + list(s.structure.confirm_timeframes):
            if tf in snap.structure or not candles_by_tf.get(tf):
                continue
            atr_tf = indic_all[tf].atr if tf in indic_all and indic_all[tf].atr else atr
            snap.structure[tf] = analyze_structure(candles_by_tf[tf], tf, s.structure, atr_tf)

        snap.regime = self._regime(snap, closes.get(60))
        snap.nearest_support, snap.nearest_resistance = nearest_zones(snap.zones, price, MIN_STRENGTH_FOR_NEAREST)
        if strike is not None:
            snap.nearest_support_to_strike, snap.nearest_resistance_to_strike = nearest_zones(snap.zones, strike, MIN_STRENGTH_FOR_NEAREST)
        snap.targets_up, snap.targets_down = self._targets(snap, price, atr)

        # --- scoring
        m60 = series.get(60)
        rl = rh = None
        if m60 is not None and len(m60.low):
            rl, rh = float(m60.low[-10:].min()), float(m60.high[-10:].max())
        ctx = ReversalContext(
            now=now, price=price, atr=atr, data_ok=data_ok, stale_reasons=list(stale_reasons),
            indicators=indic_all, series=series, zones=snap.zones, liquidity_levels=snap.liquidity_levels,
            sweeps=snap.sweeps, fvgs=snap.fvgs, structure=snap.structure, orderflow=of,
            context_tfs=list(s.structure.context_timeframes), confirm_tfs=list(s.structure.confirm_timeframes),
            zone_proximity_atr=s.levels.zone_proximity_atr, sweep_memory_s=float(s.liquidity.sweep_memory_s),
            slope_window_s=float(s.orderflow.cvd_slope_window_s), recent_low=rl, recent_high=rh,
        )
        snap.bullish = score_reversal("bullish", ctx, s.reversal)
        snap.bearish = score_reversal("bearish", ctx, s.reversal)
        if not candles_by_tf or not any(candles_by_tf.values()):
            for sc in (snap.bullish, snap.bearish):
                sc.thesis = "No candle history yet; " + sc.thesis
        return snap

    # ------------------------------------------------------------------ #
    def _regime(self, snap: AnalysisSnapshot, close60: Optional[np.ndarray]) -> str:
        if close60 is not None and len(close60) > 40:
            r = basic.log_returns(close60)[1:]
            r = r[np.isfinite(r)]
            if len(r) >= 40:
                short, long_ = float(np.std(r[-20:])), float(np.std(r[-120:]))
                if long_ > 0 and short / long_ >= 1.8:
                    return "volatile"
        trends = [snap.structure[tf].trend for tf in self.settings.structure.context_timeframes if tf in snap.structure]
        if trends and all(t == "bullish" for t in trends):
            return "trending_up"
        if trends and all(t == "bearish" for t in trends):
            return "trending_down"
        return "range"

    def _targets(self, snap: AnalysisSnapshot, price: float, atr: float) -> tuple[list[dict], list[dict]]:
        up: list[dict] = []
        down: list[dict] = []
        for g in snap.fvgs:
            if not g.active:
                continue
            lbl = f"{g.timeframe}s {g.direction} FVG"
            if g.bottom > price:
                up.append({"price": g.bottom, "source": "fvg", "label": f"{lbl} near edge"})
                up.append({"price": g.top, "source": "fvg", "label": f"{lbl} far edge"})
            elif g.top < price:
                down.append({"price": g.top, "source": "fvg", "label": f"{lbl} near edge"})
                down.append({"price": g.bottom, "source": "fvg", "label": f"{lbl} far edge"})
        for z in snap.zones:
            lbl = f"{z.kind} zone ({z.strength:.0f}; {', '.join(z.sources[:3])})"
            if z.kind == "resistance" and z.low > price:
                up.append({"price": z.low, "source": "zone", "label": f"{lbl} lower edge"})
                up.append({"price": z.high, "source": "zone", "label": f"{lbl} upper edge"})
            elif z.kind == "support" and z.high < price:
                down.append({"price": z.high, "source": "zone", "label": f"{lbl} upper edge"})
                down.append({"price": z.low, "source": "zone", "label": f"{lbl} lower edge"})
        for lv in snap.liquidity_levels:
            if lv.swept:
                continue
            lbl = f"{lv.timeframe}s {lv.kind.replace('_', ' ')}"
            if lv.side == "buy_side" and lv.price > price:
                up.append({"price": lv.price, "source": "liquidity", "label": f"Unswept buy-side liquidity ({lbl})"})
            elif lv.side == "sell_side" and lv.price < price:
                down.append({"price": lv.price, "source": "liquidity", "label": f"Unswept sell-side liquidity ({lbl})"})
        return self._dedupe(sorted(up, key=lambda t: t["price"]), atr), self._dedupe(sorted(down, key=lambda t: -t["price"]), atr)

    @staticmethod
    def _dedupe(items: list[dict], atr: float, limit: int = 8) -> list[dict]:
        out: list[dict] = []
        tol = 0.1 * atr
        for it in items:
            if out and abs(it["price"] - out[-1]["price"]) <= tol:
                continue
            out.append(it)
        return out[:limit]
