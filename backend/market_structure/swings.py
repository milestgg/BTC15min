"""Fractal swing detection (closed candles only, no look-ahead)."""

from __future__ import annotations

from typing import Sequence

import numpy as np
from numpy.lib.stride_tricks import sliding_window_view

from backend.core.models import Candle, SwingPoint


def detect_swings(candles: Sequence[Candle], left: int, right: int, timeframe: int) -> list[SwingPoint]:
    """Fractal swings.

    A swing high at bar i needs high[i] > every high of the `left` bars before it and
    high[i] >= every high of the `right` bars after it (so a flat top yields only its first bar).
    Swing lows are the mirror image. Only closed candles are used. `confirmed_ts` is the close of
    the last confirmation bar: ``candle.start + (right + 1) * timeframe`` - the earliest moment the
    swing is knowable. Labels HH/HL/LH/LL compare with the previous swing of the same kind.
    """
    cs = [c for c in candles if c.closed]
    left, right = max(int(left), 0), max(int(right), 1)
    n = len(cs)
    w = left + right + 1
    if n < w:
        return []
    h = np.array([c.high for c in cs], dtype=float)
    l = np.array([c.low for c in cs], dtype=float)
    wh = sliding_window_view(h, w)
    wl = sliding_window_view(l, w)
    ch, cl = wh[:, left], wl[:, left]
    lmax = wh[:, :left].max(axis=1) if left > 0 else np.full(len(ch), -np.inf)
    lmin = wl[:, :left].min(axis=1) if left > 0 else np.full(len(cl), np.inf)
    rmax = wh[:, left + 1 :].max(axis=1)
    rmin = wl[:, left + 1 :].min(axis=1)
    hi_idx = np.nonzero((ch > lmax) & (ch >= rmax))[0] + left
    lo_idx = np.nonzero((cl < lmin) & (cl <= rmin))[0] + left

    pts: list[tuple[int, int, str, float]] = []
    pts += [(int(i), 0, "high", float(h[i])) for i in hi_idx]
    pts += [(int(i), 1, "low", float(l[i])) for i in lo_idx]
    pts.sort()

    out: list[SwingPoint] = []
    last_high: float | None = None
    last_low: float | None = None
    for i, _, kind, price in pts:
        if kind == "high":
            label = "" if last_high is None else ("HH" if price > last_high else "LH")
            last_high = price
        else:
            label = "" if last_low is None else ("HL" if price > last_low else "LL")
            last_low = price
        start = float(cs[i].start)
        out.append(
            SwingPoint(
                ts=start, price=price, kind=kind, label=label, timeframe=timeframe,
                confirmed_ts=start + (right + 1) * timeframe,
            )
        )
    return out
