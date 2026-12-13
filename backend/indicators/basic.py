"""Basic vectorised indicators (NumPy in, NumPy out; NaN where undefined)."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Optional, Sequence

import numpy as np
from numpy.lib.stride_tricks import sliding_window_view
from scipy.signal import lfilter

from backend.core.models import Candle

SECONDS_PER_YEAR = 365 * 86400


def _arr(x) -> np.ndarray:
    return np.asarray(x, dtype=float)


def utc_day_start(ts: float) -> float:
    return ts - (ts % 86400)


def tf_weight(tf: float) -> float:
    """Heuristic importance of a timeframe in [0.35, 1]: 15s ~0.49, 60s ~0.66, 300s ~0.86, 900s 1.0."""
    tf = max(float(tf), 1.0)
    w = 0.35 + 0.65 * math.log(tf / 5.0) / math.log(900.0 / 5.0)
    return float(min(1.0, max(0.35, w)))


# --------------------------------------------------------------------------- #
# Candle arrays
# --------------------------------------------------------------------------- #
@dataclass(slots=True)
class CandleArrays:
    start: np.ndarray
    open: np.ndarray
    high: np.ndarray
    low: np.ndarray
    close: np.ndarray
    volume: np.ndarray
    buy: np.ndarray
    sell: np.ndarray
    closed: np.ndarray  # bool
    interval: int

    def __len__(self) -> int:
        return len(self.start)


def to_arrays(candles: Sequence[Candle], interval: int = 0) -> CandleArrays:
    n = len(candles)
    if n == 0:
        e = np.empty(0)
        return CandleArrays(e, e, e, e, e, e, e, e, np.empty(0, dtype=bool), interval)
    m = np.array(
        [(c.start, c.open, c.high, c.low, c.close, c.volume, c.buy_volume, c.sell_volume, c.closed) for c in candles],
        dtype=float,
    )
    return CandleArrays(
        m[:, 0].copy(), m[:, 1].copy(), m[:, 2].copy(), m[:, 3].copy(), m[:, 4].copy(),
        m[:, 5].copy(), m[:, 6].copy(), m[:, 7].copy(), m[:, 8] > 0.5,
        interval or int(candles[-1].interval),
    )


def closed_only(candles: Sequence[Candle]) -> list[Candle]:
    return [c for c in candles if c.closed]


# --------------------------------------------------------------------------- #
# Moving averages / oscillators
# --------------------------------------------------------------------------- #
def _recursive(x: np.ndarray, alpha: float, start: int, period: int) -> np.ndarray:
    """y[s+p-1] = mean(x[s:s+p]); y[i] = alpha*x[i] + (1-alpha)*y[i-1] afterwards. NaN before."""
    n = len(x)
    out = np.full(n, np.nan)
    seed_idx = start + period - 1
    if period < 1 or n <= seed_idx:
        return out
    seed = float(x[start : start + period].mean())
    out[seed_idx] = seed
    if n > seed_idx + 1:
        zi = np.array([(1.0 - alpha) * seed])
        y, _ = lfilter([alpha], [1.0, -(1.0 - alpha)], x[seed_idx + 1 :], zi=zi)
        out[seed_idx + 1 :] = y
    return out


def ema(x, period: int) -> np.ndarray:
    """EMA seeded with the SMA of the first `period` values (NaN before that)."""
    a = _arr(x)
    return _recursive(a, 2.0 / (period + 1.0), 0, int(period))


def rsi(close, period: int = 14) -> np.ndarray:
    """Wilder RSI. First defined value at index `period`."""
    c = _arr(close)
    n = len(c)
    out = np.full(n, np.nan)
    if n <= period:
        return out
    d = np.diff(c)
    gain = np.concatenate(([0.0], np.maximum(d, 0.0)))
    loss = np.concatenate(([0.0], np.maximum(-d, 0.0)))
    ag = _recursive(gain, 1.0 / period, 1, period)
    al = _recursive(loss, 1.0 / period, 1, period)
    ok = ~np.isnan(ag)
    with np.errstate(divide="ignore", invalid="ignore"):
        rs = ag / al
        r = 100.0 - 100.0 / (1.0 + rs)
    r = np.where(al == 0, np.where(ag == 0, 50.0, 100.0), r)
    out[ok] = r[ok]
    return out


def atr(high, low, close, period: int = 14) -> np.ndarray:
    """Wilder ATR (first TR = high-low). First defined value at index period-1."""
    h, l, c = _arr(high), _arr(low), _arr(close)
    n = len(c)
    if n == 0:
        return np.full(0, np.nan)
    pc = np.concatenate(([c[0]], c[:-1]))
    tr = np.maximum(h - l, np.maximum(np.abs(h - pc), np.abs(l - pc)))
    tr[0] = h[0] - l[0]
    return _recursive(tr, 1.0 / period, 0, int(period))


# --------------------------------------------------------------------------- #
# VWAP
# --------------------------------------------------------------------------- #
def vwap_series(candles: Sequence[Candle], session_start: float) -> np.ndarray:
    """Cumulative typical-price VWAP from `session_start`; NaN before it / while volume is zero."""
    n = len(candles)
    out = np.full(n, np.nan)
    if n == 0:
        return out
    st = np.array([c.start for c in candles], dtype=float)
    tp = np.array([(c.high + c.low + c.close) / 3.0 for c in candles])
    v = np.array([c.volume for c in candles], dtype=float)
    m = st >= session_start
    v = np.where(m, v, 0.0)
    cpv = np.cumsum(tp * v)
    cv = np.cumsum(v)
    ok = m & (cv > 0)
    out[ok] = cpv[ok] / cv[ok]
    return out


def vwap(candles: Sequence[Candle], session_start: float) -> Optional[float]:
    s = vwap_series(candles, session_start)
    if len(s) == 0 or not np.isfinite(s[-1]):
        return None
    return float(s[-1])


# --------------------------------------------------------------------------- #
# Returns / volatility / z-score
# --------------------------------------------------------------------------- #
def log_returns(close) -> np.ndarray:
    c = _arr(close)
    out = np.full(len(c), np.nan)
    if len(c) > 1:
        with np.errstate(divide="ignore", invalid="ignore"):
            out[1:] = np.log(c[1:] / c[:-1])
    return out


def realized_vol(close, interval_s: float, window: int) -> float:
    """Annualised stdev (ddof=1) of the last `window` log returns, sqrt(seconds_per_year/interval) scaled. NaN if <2."""
    r = log_returns(close)[1:]
    r = r[np.isfinite(r)]
    if window > 0:
        r = r[-window:]
    if len(r) < 2:
        return float("nan")
    return float(np.std(r, ddof=1) * math.sqrt(SECONDS_PER_YEAR / float(interval_s)))


def zscore(x, window: int) -> np.ndarray:
    """Rolling z-score (population std, window includes the current value). std==0 -> 0.0."""
    a = _arr(x)
    n = len(a)
    out = np.full(n, np.nan)
    if window < 2 or n < window:
        return out
    w = sliding_window_view(a, window)
    mu = w.mean(axis=1)
    sd = w.std(axis=1)
    with np.errstate(divide="ignore", invalid="ignore"):
        z = np.where(sd > 0, (a[window - 1 :] - mu) / sd, 0.0)
    out[window - 1 :] = z
    return out


def last_finite(a: np.ndarray) -> Optional[float]:
    if a is None or len(a) == 0:
        return None
    v = a[-1]
    return float(v) if np.isfinite(v) else None
