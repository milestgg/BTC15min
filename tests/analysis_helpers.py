"""Synthetic data builders shared by the analysis tests (indicators / structure / reversal)."""

from __future__ import annotations

from typing import Optional, Sequence

import numpy as np

from backend.core.models import BookSnapshot, Candle, Trade

T0 = 1_700_000_000 - (1_700_000_000 % 86400)  # a UTC day start


def candle(start: int, o: float, h: float, l: float, c: float, interval: int = 60, v: float = 1.0,
           closed: bool = True, buy: float = 0.0, sell: float = 0.0) -> Candle:
    return Candle(start=int(start), interval=interval, open=o, high=h, low=l, close=c, volume=v,
                  buy_volume=buy, sell_volume=sell, closed=closed)


def from_rows(rows: Sequence[tuple], interval: int = 60, t0: int = T0, vols: Optional[Sequence[float]] = None,
              last_closed: bool = True) -> list[Candle]:
    """rows: (open, high, low, close)."""
    out = []
    for i, (o, h, l, c) in enumerate(rows):
        v = vols[i] if vols is not None else 1.0
        out.append(candle(t0 + i * interval, o, h, l, c, interval, v, closed=True))
    if out and not last_closed:
        out[-1].closed = False
    return out


def from_closes(closes: Sequence[float], interval: int = 60, t0: int = T0, pad: float = 0.05, v: float = 1.0) -> list[Candle]:
    out = []
    prev = closes[0]
    for i, c in enumerate(closes):
        o = prev
        out.append(candle(t0 + i * interval, o, max(o, c) + pad, min(o, c) - pad, c, interval, v))
        prev = c
    return out


def legs(vertices: Sequence[float], bars: int = 5) -> list[float]:
    """Piecewise-linear closes through `vertices` with `bars` candles per leg (vertex included)."""
    out = [float(vertices[0])]
    for a, b in zip(vertices[:-1], vertices[1:]):
        out += list(np.linspace(a, b, bars + 1)[1:])
    return out


def mirror_rows(rows: Sequence[tuple], axis: float = 2000.0) -> list[tuple]:
    return [(axis - o, axis - l, axis - h, axis - c) for (o, h, l, c) in rows]


def sweep_base_rows(n_after_swing: int = 5) -> list[tuple]:
    """A flat range 998-1002 with one swing low at 995 (index 8) confirmed after 3 more bars; then `n_after_swing - 3` extra base bars."""
    base = (1000.0, 1002.0, 998.0, 1001.0)
    rows = [base] * 8
    rows.append((999.0, 1000.0, 995.0, 999.0))  # swing low 995
    rows += [base] * (3 + max(n_after_swing - 3, 0))
    return rows


def random_walk_candles(n_by_interval: dict[int, int], end_ts: int, seed: int = 1, start_price: float = 100_000.0,
                        sigma_per_sec: float = 0.00005) -> dict[int, list[Candle]]:
    """Closed candles for several intervals from ONE 1-second random-walk path (so they are mutually consistent)."""
    rng = np.random.default_rng(seed)
    span = max(n * iv for iv, n in n_by_interval.items())
    n_sec = span
    rets = rng.normal(0, sigma_per_sec, n_sec)
    path = start_price * np.exp(np.cumsum(rets))
    path = np.concatenate(([start_price], path))
    vol = rng.gamma(2.0, 0.5, n_sec)
    buyfrac = rng.uniform(0.3, 0.7, n_sec)
    t_start = end_ts - n_sec
    out: dict[int, list[Candle]] = {}
    for iv, n in n_by_interval.items():
        m = n * iv
        p = path[n_sec - m : n_sec + 1]
        o = p[:-1].reshape(n, iv)[:, 0]
        c = p[1:].reshape(n, iv)[:, -1]
        seg = p[1:].reshape(n, iv)
        h = np.maximum(seg.max(axis=1), o)
        l = np.minimum(seg.min(axis=1), o)
        v = vol[n_sec - m :].reshape(n, iv).sum(axis=1)
        bv = (vol[n_sec - m :] * buyfrac[n_sec - m :]).reshape(n, iv).sum(axis=1)
        starts = t_start + (n_sec - m) + np.arange(n) * iv
        out[iv] = [
            Candle(start=int(starts[i]), interval=iv, open=float(o[i]), high=float(h[i]), low=float(l[i]), close=float(c[i]),
                   volume=float(v[i]), buy_volume=float(bv[i]), sell_volume=float(v[i] - bv[i]), trades=5, closed=True)
            for i in range(n)
        ]
    return out


def make_book(mid: float = 100_000.0, n: int = 200, tick: float = 0.5, size: float = 0.5, wall_at: Optional[int] = None,
              wall_size: float = 10.0, ts: float = 0.0, seed: int = 0) -> BookSnapshot:
    rng = np.random.default_rng(seed)
    bids = [(mid - tick * (i + 1) + tick / 2, float(size * rng.uniform(0.5, 1.5))) for i in range(n)]
    asks = [(mid + tick * (i + 1) - tick / 2, float(size * rng.uniform(0.5, 1.5))) for i in range(n)]
    if wall_at is not None:
        bids[wall_at] = (bids[wall_at][0], wall_size)
    return BookSnapshot(ts=ts, bids=bids, asks=asks)


def make_trades(now: float, n: int, window_s: float, price: float = 100_000.0, seed: int = 0, buy_share: float = 0.5) -> list[Trade]:
    rng = np.random.default_rng(seed)
    ts = np.sort(now - rng.uniform(0, window_s, n))
    px = price + np.cumsum(rng.normal(0, 0.5, n))
    return [Trade(ts=float(ts[i]), price=float(px[i]), size=float(rng.gamma(1.5, 0.05)),
                  side="buy" if rng.random() < buy_share else "sell") for i in range(n)]
