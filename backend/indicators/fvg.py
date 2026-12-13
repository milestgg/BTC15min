"""Fair value gap (three-candle imbalance) detection with fill / invalidation tracking."""

from __future__ import annotations

from typing import Sequence

import numpy as np

from backend.core.config import FvgCfg
from backend.core.models import FVG, Candle


def detect_fvgs(
    candles: Sequence[Candle],
    timeframe: int,
    price: float,
    cfg: FvgCfg,
    atr: float,
    include_inactive: bool = False,
) -> list[FVG]:
    """Detect FVGs on closed candles.

    bullish: candle3.low > candle1.high -> gap [c1.high, c3.low]; filled as price trades DOWN into it.
    bearish: candle3.high < candle1.low -> gap [c3.high, c1.low]; filled as price trades UP into it.
    Gaps smaller than ``min_size_atr * atr`` are ignored. After creation fill % is the deepest
    penetration of later candles (the forming candle's range counts for fill, live data) and the gap is
    invalidated when a later *closed* candle closes fully through it. Active = not 100 % filled, not
    invalidated and younger than ``max_age_bars``. Returns active gaps (newest first, at most
    ``max_active_per_tf``) unless ``include_inactive``. id = ``<tf>-<created_ts>-<dir>``.
    """
    if not cfg.enabled:
        return []
    allc = list(candles)[-(cfg.max_age_bars + 40):]
    closed = [c for c in allc if c.closed]
    n = len(closed)
    if n < 3:
        return []
    forming = allc[-1] if (allc and not allc[-1].closed) else None
    h = np.array([c.high for c in closed])
    l = np.array([c.low for c in closed])
    cl = np.array([c.close for c in closed])
    min_size = max(cfg.min_size_atr * atr, 0.0) if atr and atr > 0 else 0.0

    bull = np.nonzero((l[2:] - h[:-2]) > 0)[0]  # c1 index
    bear = np.nonzero((l[:-2] - h[2:]) > 0)[0]
    f_hi = forming.high if forming else -np.inf
    f_lo = forming.low if forming else np.inf

    out: list[FVG] = []

    def build(k: int, direction: str) -> None:
        i3 = k + 2
        if direction == "bullish":
            bottom, top = float(h[k]), float(l[i3])
        else:
            bottom, top = float(h[i3]), float(l[k])
        size = top - bottom
        if size <= 0 or size < min_size:
            return
        age = n - 1 - i3
        sub_h, sub_l, sub_c = h[i3 + 1 :], l[i3 + 1 :], cl[i3 + 1 :]
        invalidated = False
        if direction == "bullish":
            pen = top - min(float(sub_l.min()) if len(sub_l) else np.inf, f_lo)
            if len(sub_c) and (sub_c < bottom).any():
                invalidated = True
        else:
            pen = max(float(sub_h.max()) if len(sub_h) else -np.inf, f_hi) - bottom
            if len(sub_c) and (sub_c > top).any():
                invalidated = True
        pen = 0.0 if not np.isfinite(pen) else pen
        fill = float(min(max(pen / size, 0.0), 1.0) * 100.0)
        if invalidated:
            fill = 100.0
        active = (not invalidated) and fill < 100.0 and age <= cfg.max_age_bars
        created = float(closed[i3].start)
        out.append(
            FVG(
                id=f"{timeframe}-{int(created)}-{direction}", direction=direction, timeframe=timeframe,  # type: ignore[arg-type]
                top=top, bottom=bottom, created_ts=created, size=size, age_bars=int(age), fill_pct=fill,
                active=bool(active), invalidated=bool(invalidated), distance=(top + bottom) / 2.0 - price,
            )
        )

    for k in bull:
        build(int(k), "bullish")
    for k in bear:
        build(int(k), "bearish")
    out.sort(key=lambda g: -g.created_ts)
    if include_inactive:
        return out
    act = [g for g in out if g.active]
    return act[: cfg.max_active_per_tf]
