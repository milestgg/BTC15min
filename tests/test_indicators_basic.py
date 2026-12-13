import math

import numpy as np
import pytest

from backend.indicators import basic
from tests.analysis_helpers import T0, candle


def test_ema_hand_computed():
    out = basic.ema([1, 2, 3, 4, 5], 3)
    assert np.isnan(out[:2]).all()
    # seed = SMA(1,2,3)=2 ; alpha=0.5
    assert out[2] == pytest.approx(2.0)
    assert out[3] == pytest.approx(3.0)
    assert out[4] == pytest.approx(4.0)


def test_ema_short_input_is_nan():
    assert np.isnan(basic.ema([1, 2], 5)).all()


def test_rsi_wilder_hand_computed():
    out = basic.rsi([1, 2, 1, 2, 3], 2)
    assert np.isnan(out[:2]).all()
    assert out[2] == pytest.approx(50.0)
    assert out[3] == pytest.approx(75.0)  # ag=.75 al=.25
    assert out[4] == pytest.approx(87.5)  # ag=.875 al=.125


def test_rsi_extremes():
    assert basic.rsi(np.arange(1, 30, dtype=float), 14)[-1] == pytest.approx(100.0)
    assert basic.rsi(np.arange(30, 1, -1, dtype=float), 14)[-1] == pytest.approx(0.0)
    assert basic.rsi(np.ones(30), 14)[-1] == pytest.approx(50.0)


def test_atr_wilder_hand_computed():
    h, l, c = [10, 12, 11], [8, 9, 9], [9, 11, 10]
    out = basic.atr(h, l, c, 2)
    assert np.isnan(out[0])
    assert out[1] == pytest.approx(2.5)  # mean(TR0=2, TR1=3)
    assert out[2] == pytest.approx(2.25)  # (2.5*1 + 2)/2


def test_vwap_and_series_session_reset():
    cs = [
        candle(T0 - 60, 10, 10, 10, 10, v=100),  # previous session, excluded
        candle(T0, 10, 12, 8, 10, v=2),  # tp = 10
        candle(T0 + 60, 20, 22, 18, 20, v=1),  # tp = 20
    ]
    s = basic.vwap_series(cs, T0)
    assert np.isnan(s[0])
    assert s[1] == pytest.approx(10.0)
    assert s[2] == pytest.approx((10 * 2 + 20 * 1) / 3)
    assert basic.vwap(cs, T0) == pytest.approx(40 / 3)
    assert basic.vwap([candle(T0, 1, 1, 1, 1, v=0)], T0) is None
    assert basic.utc_day_start(T0 + 5000) == T0


def test_log_returns():
    r = basic.log_returns([100, 110, 99])
    assert np.isnan(r[0])
    assert r[1] == pytest.approx(math.log(1.1))
    assert r[2] == pytest.approx(math.log(0.9))


def test_realized_vol_annualised():
    rets = [0.01, -0.01, 0.01, -0.01]
    close = 100 * np.exp(np.cumsum([0] + rets))
    expect = math.sqrt(4 * 0.01**2 / 3) * math.sqrt(365 * 86400 / 60)
    assert basic.realized_vol(close, 60, 10) == pytest.approx(expect)
    assert math.isnan(basic.realized_vol([100.0], 60, 10))


def test_zscore_hand_computed():
    z = basic.zscore([1, 2, 3, 4], 3)
    assert np.isnan(z[:2]).all()
    expect = 1 / math.sqrt(2 / 3)
    assert z[2] == pytest.approx(expect)
    assert z[3] == pytest.approx(expect)
    assert basic.zscore([5, 5, 5], 3)[2] == 0.0


def test_tf_weight_monotonic():
    ws = [basic.tf_weight(t) for t in (1, 15, 60, 300, 900)]
    assert ws == sorted(ws) and ws[-1] == 1.0 and ws[0] >= 0.35
