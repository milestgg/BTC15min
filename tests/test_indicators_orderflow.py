import numpy as np
import pytest

from backend.core.config import OrderFlowCfg
from backend.core.models import BookSnapshot, Candle, OrderFlowState, Trade
from backend.indicators.orderflow import compute_orderflow, order_book_imbalance

CFG = OrderFlowCfg()
NOW = 1_700_000_000.0


def _book(bids, asks):
    return BookSnapshot(ts=NOW, bids=bids, asks=asks)


def test_obi_formula_and_distance_filter():
    b = _book([(100.0, 3.0), (99.95, 1.0)], [(100.02, 1.0), (100.05, 1.0)])
    assert order_book_imbalance(b, 25, 10.0) == pytest.approx((4 - 2) / 6)
    far = _book([(100.0, 3.0), (99.95, 1.0), (99.0, 100.0)], [(100.02, 1.0), (100.05, 1.0)])
    assert order_book_imbalance(far, 25, 10.0) == pytest.approx((4 - 2) / 6)  # 99.0 is ~100bps away
    assert order_book_imbalance(far, 1, 10.0) == pytest.approx((3 - 1) / 4)  # depth limit
    assert order_book_imbalance(_book([], []), 25, 10) is None
    assert order_book_imbalance(None, 25, 10) is None


def _tr(ts, size, side, price=100_000.0):
    return Trade(ts=ts, price=price, size=size, side=side)


def test_cvd_slope_and_volumes():
    trades = [
        _tr(NOW - 400, 50.0, "buy"),  # outside cvd window
        _tr(NOW - 100, 2.0, "sell"),  # previous slope window (60-120 s ago)
        _tr(NOW - 30, 3.0, "buy"),
        _tr(NOW - 10, 1.0, "sell"),
    ]
    st = compute_orderflow(trades, None, [], [], NOW, CFG, 50.0)
    assert st.cvd == pytest.approx(-2 + 3 - 1)
    assert st.cvd_slope == pytest.approx(2.0)  # (3-1) per 1 minute
    assert st.cvd_slope_prev == pytest.approx(-2.0)
    assert (st.aggressive_buy_vol, st.aggressive_sell_vol) == (3.0, 1.0)
    assert st.aggressive_sell_vol_prev == 2.0
    assert st.buy_pressure == pytest.approx(0.75)
    assert any("may be pulled or spoofed" in n for n in st.notes)


def test_future_trades_ignored():
    st = compute_orderflow([_tr(NOW + 5, 9.0, "buy")], None, [], [], NOW, CFG, 50.0)
    assert st.cvd == 0.0


def _candles_1s(n, last_scale=1.0, seed=0, last_n=60):
    rng = np.random.default_rng(seed)
    out = []
    for i in range(n):
        v = float(rng.uniform(0.5, 1.5)) * (last_scale if i >= n - last_n else 1.0)
        out.append(Candle(start=int(NOW) - n + i, interval=1, open=1, high=1, low=1, close=1, volume=v, closed=True))
    return out


def test_volume_stats_spike():
    st = compute_orderflow([], None, _candles_1s(1500, 6.0), [], NOW, CFG, 50.0)
    assert st.volume_z is not None and st.volume_z > 5 and st.volume_spike
    assert st.rel_volume > 4
    calm = compute_orderflow([], None, _candles_1s(1500, 1.0), [], NOW, CFG, 50.0)
    assert abs(calm.volume_z) < 2.5 and not calm.volume_spike


def test_absorption_bullish_and_not_when_price_moves():
    c1 = _candles_1s(1500, 6.0)
    sells = [_tr(NOW - 55 + i * 5, 1.0, "sell", 100_000.0 + (i % 2)) for i in range(11)] + [_tr(NOW - 20, 0.5, "buy")]
    st = compute_orderflow(sells, None, c1, [], NOW, CFG, atr=50.0)
    assert st.absorption == "bullish"
    moving = [_tr(NOW - 55 + i * 5, 1.0, "sell", 100_000.0 - i * 5) for i in range(11)]  # -50 move > 0.15*50
    assert compute_orderflow(moving, None, c1, [], NOW, CFG, atr=50.0).absorption is None
    buys = [_tr(NOW - 55 + i * 5, 1.0, "buy", 100_000.0) for i in range(11)]
    assert compute_orderflow(buys, None, c1, [], NOW, CFG, atr=50.0).absorption == "bearish"
    quiet = compute_orderflow(sells, None, _candles_1s(1500, 1.0), [], NOW, CFG, atr=50.0)
    assert quiet.absorption is None


def _div_trades(bullish=True):
    """60 buckets of 5 s. Half A: price falls to a low (99,900) on heavy selling.
    Half B: price rebounds then makes a LOWER low (99,870) but net selling is lighter, so CVD makes a HIGHER low."""
    trades = []
    for i in range(60):
        t = NOW - 300 + 5 * i + 2.5
        if i < 30:
            px = 100_000 - 100 * min(i, 25) / 25 + (4 * (i - 25) if i > 25 else 0)
            delta = -1.0
        else:
            j = i - 30
            px = 99_920 + 8 * j if j < 10 else 100_000 - (j - 10) * 6.5
            delta = 0.5 if j < 20 else -0.2
        trades.append(_tr(t, abs(delta), "buy" if delta > 0 else "sell", px))
    if not bullish:  # mirror prices and flow
        for t in trades:
            t.price = 200_000 - t.price
            t.side = "buy" if t.side == "sell" else "sell"
    return trades


def test_divergence_bullish_and_bearish():
    st = compute_orderflow(_div_trades(True), None, [], [], NOW, CFG, atr=50.0)
    assert st.divergence == "bullish"
    st2 = compute_orderflow(_div_trades(False), None, [], [], NOW, CFG, atr=50.0)
    assert st2.divergence == "bearish"
    # same CVD path but no lower low -> none
    flat = _div_trades(True)
    for t in flat:
        t.price = 100_000.0 + (t.ts - NOW) * 0.01
    assert compute_orderflow(flat, None, [], [], NOW, CFG, atr=50.0).divergence is None


def test_walls_and_replenishment():
    bids = [(100.0 - 0.5 * i, 1.0) for i in range(30)]
    asks = [(100.5 + 0.5 * i, 1.0) for i in range(30)]
    bids[3] = (bids[3][0], 20.0)
    b1 = BookSnapshot(ts=NOW, bids=bids, asks=asks)
    st1 = compute_orderflow([], b1, [], [], NOW, CFG, 1.0)
    assert st1.bid_walls == [(98.5, 20.0)] and st1.ask_walls == []
    assert st1.replenishment == {}
    # best bid shrinks from 1.0 to 0.25 (hit, not refilled)
    bids2 = list(bids)
    bids2[0] = (100.0, 0.25)
    st2 = compute_orderflow([], BookSnapshot(ts=NOW + 1, bids=bids2, asks=asks), [], [], NOW + 1, CFG, 1.0, prev=st1)
    assert st2.replenishment["bid"] == pytest.approx(0.25)
    assert st2.replenishment["ask"] == pytest.approx(1.0)
