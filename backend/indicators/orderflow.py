"""Order-flow metrics from the Coinbase book and aggressor-tagged trades.

Caveat (also emitted in `OrderFlowState.notes`): displayed book liquidity can be pulled or spoofed and may not persist.
"""

from __future__ import annotations

import math
from typing import Optional, Sequence

import numpy as np

from backend.core.config import OrderFlowCfg
from backend.core.models import BookSnapshot, Candle, OrderFlowState, PriceLevel, Trade

DISPLAY_NOTE = "Displayed book liquidity (OBI, walls) may be pulled or spoofed and may not persist."
BUCKET_S = 5


def order_book_imbalance(book: Optional[BookSnapshot], depth_levels: int, max_distance_bps: float) -> Optional[float]:
    """(bid vol - ask vol) / (bid vol + ask vol) over up to `depth_levels` levels per side within `max_distance_bps` of mid."""
    if book is None or not book.valid or not book.bids or not book.asks:
        return None
    mid = book.mid
    if mid is None or mid <= 0:
        return None
    lim = mid * max_distance_bps / 1e4
    bv = sum(s for p, s in book.bids[:depth_levels] if mid - p <= lim)
    av = sum(s for p, s in book.asks[:depth_levels] if p - mid <= lim)
    tot = bv + av
    if tot <= 0:
        return None
    return float((bv - av) / tot)


def _walls(levels: Sequence[PriceLevel], multiple: float, top: int = 5) -> list[PriceLevel]:
    lv = list(levels[:100])
    if len(lv) < 5:
        return []
    med = float(np.median([s for _, s in lv]))
    if med <= 0:
        return []
    w = [(p, s) for p, s in lv if s >= multiple * med]
    w.sort(key=lambda x: -x[1])
    return w[:top]


def _volume_stats(candles_1s: Sequence[Candle], candles_60: Sequence[Candle], now: float, cfg: OrderFlowCfg) -> tuple[Optional[float], Optional[float]]:
    """(rel_volume, volume_z) of the latest `rel_volume_window_s` of volume vs the baseline.

    Preferred source: closed 1s candles - rolling window sums over the baseline, using only
    non-overlapping history. Fallback: last closed 60s candle vs the previous closed 60s candles.
    """
    w, base = cfg.rel_volume_window_s, cfg.rel_volume_baseline_s
    c1 = [c for c in list(candles_1s)[-(base + 2 * w + 10):] if c.closed and c.start + c.interval <= now]
    if c1:
        iv = c1[0].interval
        wn = max(1, int(round(w / iv)))
        first = c1[0].start
        L = int((c1[-1].start - first) // iv) + 1
        if L >= 2 * wn + wn:
            v = np.zeros(L)
            idx = np.array([int((c.start - first) // iv) for c in c1])
            v[idx] = [c.volume for c in c1]
            cs = np.concatenate(([0.0], np.cumsum(v)))
            roll = cs[wn:] - cs[:-wn]
            latest = float(roll[-1])
            hist = roll[:-wn][-int(base / iv):]
            if len(hist) >= wn:
                mean, sd = float(hist.mean()), float(hist.std())
                rel = latest / mean if mean > 0 else None
                z = (latest - mean) / sd if sd > 0 else (0.0 if mean > 0 else None)
                return rel, z
    c60 = [c for c in candles_60 if c.closed and c.start + c.interval <= now][-31:]
    if len(c60) >= 6:
        latest = c60[-1].volume
        hist = np.array([c.volume for c in c60[:-1]])
        mean, sd = float(hist.mean()), float(hist.std())
        rel = latest / mean if mean > 0 else None
        z = (latest - mean) / sd if sd > 0 else (0.0 if mean > 0 else None)
        return rel, z
    return None, None


def _divergence(ts: np.ndarray, px: np.ndarray, sg: np.ndarray, now: float, lookback: int, atr: Optional[float]) -> Optional[str]:
    """Price lower low vs CVD higher low (bullish) / price higher high vs CVD lower high (bearish).

    The lookback window is bucketed (5 s); the older and the newer half each contribute their extreme.
    """
    nb = int(lookback // BUCKET_S)
    if nb < 8 or len(ts) < 10:
        return None
    t0 = now - lookback
    m = ts > t0
    if m.sum() < 10:
        return None
    idx = np.minimum(((ts[m] - t0) // BUCKET_S).astype(int), nb - 1)
    pxm, sgm = px[m], sg[m]
    cnt = np.bincount(idx, minlength=nb)
    if (cnt > 0).sum() < 8:
        return None
    lo = np.full(nb, np.inf)
    hi = np.full(nb, -np.inf)
    np.minimum.at(lo, idx, pxm)
    np.maximum.at(hi, idx, pxm)
    cvd = np.cumsum(np.bincount(idx, weights=sgm, minlength=nb))
    half = nb // 2
    eps = 0.05 * atr if atr and atr > 0 else 0.0
    iA, iB = int(np.argmin(lo[:half])), half + int(np.argmin(lo[half:]))
    jA, jB = int(np.argmax(hi[:half])), half + int(np.argmax(hi[half:]))
    bull = bool(np.isfinite(lo[iA]) and np.isfinite(lo[iB]) and lo[iB] < lo[iA] - eps and cvd[iB] > cvd[iA])
    bear = bool(np.isfinite(hi[jA]) and np.isfinite(hi[jB]) and hi[jB] > hi[jA] + eps and cvd[jB] < cvd[jA])
    if bull and not bear:
        return "bullish"
    if bear and not bull:
        return "bearish"
    return None


def compute_orderflow(
    trades: Sequence[Trade],
    book: Optional[BookSnapshot],
    candles_1s: Sequence[Candle],
    candles_60: Sequence[Candle],
    now: float,
    cfg: OrderFlowCfg,
    atr: Optional[float],
    prev: Optional[OrderFlowState] = None,
) -> OrderFlowState:
    """Compute the order-flow state at `now` (trades with ts > now are ignored).

    * cvd: net aggressive volume (buy - sell, BTC) over `cvd_window_s`.
    * cvd_slope: net aggressive volume per minute over the last `cvd_slope_window_s`; `cvd_slope_prev` is the
      same for the window before it. aggressive_buy/sell_vol(_prev) use the same two windows.
    * absorption: over the last `rel_volume_window_s`, volume_z >= absorption_min_volume_z, one side >= 60 % of
      aggressive volume and |price move| <= absorption_max_move_atr * ATR => the dominant side was absorbed
      (heavy selling => bullish, heavy buying => bearish).
    * replenishment (needs `prev`): size now at the previous best bid/ask price divided by its previous size
      (capped at 2). < 1: that level was consumed/pulled; >= 1: restored or growing (refill).
    """
    st = OrderFlowState()
    st.notes.append(DISPLAY_NOTE)
    w = float(cfg.cvd_slope_window_s)
    horizon = max(cfg.cvd_window_s, cfg.divergence_lookback_s, 2 * w, cfg.rel_volume_window_s)
    t0 = now - horizon
    ts_l: list[float] = []
    px_l: list[float] = []
    sg_l: list[float] = []
    for t in reversed(trades):
        if t.ts > now:
            continue
        if t.ts <= t0:
            break
        ts_l.append(t.ts)
        px_l.append(t.price)
        sg_l.append(t.size if t.side == "buy" else -t.size)
    ts = np.array(ts_l[::-1])
    px = np.array(px_l[::-1])
    sg = np.array(sg_l[::-1])

    if len(ts):
        st.cvd = float(sg[ts > now - cfg.cvd_window_s].sum())
        rec = sg[ts > now - w]
        pre = sg[(ts > now - 2 * w) & (ts <= now - w)]
        st.aggressive_buy_vol = float(rec[rec > 0].sum())
        st.aggressive_sell_vol = float(-rec[rec < 0].sum())
        st.aggressive_buy_vol_prev = float(pre[pre > 0].sum())
        st.aggressive_sell_vol_prev = float(-pre[pre < 0].sum())
        mins = w / 60.0
        st.cvd_slope = float(rec.sum() / mins)
        st.cvd_slope_prev = float(pre.sum() / mins)
        tot = st.aggressive_buy_vol + st.aggressive_sell_vol
        st.buy_pressure = float(st.aggressive_buy_vol / tot) if tot > 0 else 0.5
    else:
        st.notes.append("No recent trades.")

    # volume
    st.rel_volume, st.volume_z = _volume_stats(candles_1s, candles_60, now, cfg)
    st.volume_spike = bool(st.volume_z is not None and st.volume_z >= cfg.volume_spike_z)

    # book
    if book is not None and book.valid and book.bids and book.asks:
        st.obi = order_book_imbalance(book, cfg.obi_depth_levels, cfg.obi_max_distance_bps)
        st.bid_walls = _walls(book.bids, cfg.wall_multiple)
        st.ask_walls = _walls(book.asks, cfg.wall_multiple)
        st.book_top = {"bid": [tuple(x) for x in book.bids[:10]], "ask": [tuple(x) for x in book.asks[:10]]}  # type: ignore[misc]
        if prev is not None and prev.book_top:
            rep: dict[str, float] = {}
            for side, cur in (("bid", book.bids), ("ask", book.asks)):
                old = prev.book_top.get(side) or []
                if old and old[0][1] > 0:
                    p0, s0 = old[0]
                    size_now = next((s for p, s in cur[:10] if abs(p - p0) < 1e-9), 0.0)
                    rep[side] = float(min(size_now / s0, 2.0))
            st.replenishment = rep
    else:
        st.notes.append("No valid order book.")

    # absorption
    rw = float(cfg.rel_volume_window_s)
    if len(ts) and atr and atr > 0 and st.volume_z is not None:
        m = ts > now - rw
        if m.sum() >= 2:
            s_w = sg[m]
            buy_w, sell_w = float(s_w[s_w > 0].sum()), float(-s_w[s_w < 0].sum())
            tot = buy_w + sell_w
            move = float(px[m][-1] - px[m][0])
            if tot > 0 and st.volume_z >= cfg.absorption_min_volume_z and abs(move) <= cfg.absorption_max_move_atr * atr:
                if sell_w / tot >= 0.6:
                    st.absorption = "bullish"
                    st.notes.append(f"Bullish absorption: {sell_w:.2f} BTC aggressive selling (vol z {st.volume_z:.1f}) with price move {move:+.1f}.")
                elif buy_w / tot >= 0.6:
                    st.absorption = "bearish"
                    st.notes.append(f"Bearish absorption: {buy_w:.2f} BTC aggressive buying (vol z {st.volume_z:.1f}) with price move {move:+.1f}.")

    if len(ts):
        st.divergence = _divergence(ts, px, sg, now, cfg.divergence_lookback_s, atr)  # type: ignore[assignment]
        if st.divergence:
            st.notes.append(f"{st.divergence.capitalize()} CVD divergence over {cfg.divergence_lookback_s}s.")
    for v in (st.cvd, st.cvd_slope):
        if not math.isfinite(v):
            st.cvd = 0.0
            st.cvd_slope = 0.0
    return st
