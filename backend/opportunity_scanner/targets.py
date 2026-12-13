"""BTC target / invalidation selection for a contract direction (used before project_contract)."""

from __future__ import annotations

from typing import Optional

from backend.core.config import Settings
from backend.core.models import AnalysisSnapshot, Direction


def atr_for(analysis: AnalysisSnapshot, settings: Settings) -> float:
    """60 s ATR if available, else fallback_atr_bps of price."""
    ind = analysis.indicators.get(60) if analysis.indicators else None
    if ind is not None and ind.atr is not None and ind.atr > 0:
        return float(ind.atr)
    return analysis.price * settings.scanner.fallback_atr_bps / 1e4


def select_target(direction: Direction, analysis: AnalysisSnapshot, settings: Settings) -> tuple[Optional[float], str]:
    """Nearest candidate (targets_up for UP, targets_down for DOWN) at least min_target_distance_atr * ATR away."""
    atr = atr_for(analysis, settings)
    min_dist = settings.scanner.min_target_distance_atr * atr
    cands = analysis.targets_up if direction == "UP" else analysis.targets_down
    best: Optional[dict] = None
    for c in cands or []:
        p = float(c["price"])
        d = (p - analysis.price) if direction == "UP" else (analysis.price - p)
        if d >= min_dist and (best is None or d < ((float(best["price"]) - analysis.price) if direction == "UP" else (analysis.price - float(best["price"])))):
            best = c
    if best is None:
        return None, ""
    src = f"{best.get('source', '')} {best.get('label', '')}".strip()
    return float(best["price"]), src


def select_invalidation(direction: Direction, analysis: AnalysisSnapshot, settings: Settings) -> Optional[float]:
    """UP: below the extreme of the latest non-failed bullish sweep (within sweep memory), else below nearest
    support, else price - 1 ATR; minus invalidation_buffer_atr * ATR. DOWN is the mirror image."""
    atr = atr_for(analysis, settings)
    buf = settings.projection.invalidation_buffer_atr * atr
    want = "bullish" if direction == "UP" else "bearish"
    memory = settings.liquidity.sweep_memory_s
    sweeps = [
        s for s in analysis.sweeps
        if s.direction == want and s.status != "failed" and (analysis.ts - s.ts) <= memory
    ]
    sgn = -1.0 if direction == "UP" else 1.0  # invalidation lies on this side of price
    level: Optional[float] = None
    if sweeps:
        sw = max(sweeps, key=lambda s: s.ts)
        level = sw.extreme_price
    elif direction == "UP" and analysis.nearest_support is not None:
        level = analysis.nearest_support.low
    elif direction == "DOWN" and analysis.nearest_resistance is not None:
        level = analysis.nearest_resistance.high
    inv = None if level is None else level + sgn * buf
    if inv is None or (direction == "UP" and inv >= analysis.price) or (direction == "DOWN" and inv <= analysis.price):
        inv = analysis.price + sgn * atr
    return inv


def plan_levels(direction: Direction, analysis: AnalysisSnapshot, settings: Settings) -> tuple[Optional[float], str, Optional[float]]:
    """(btc_target, target_source, btc_invalidation) to feed into project_contract."""
    t, src = select_target(direction, analysis, settings)
    return t, src, select_invalidation(direction, analysis, settings)
