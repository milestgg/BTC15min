from backend.core.config import LiquidityCfg
from backend.core.models import OrderFlowState
from backend.indicators.liquidity import detect_sweeps, find_liquidity_levels
from tests.analysis_helpers import T0, from_rows, mirror_rows, sweep_base_rows

CFG = LiquidityCfg(timeframes=[60])
ATR = 4.0  # min pen 0.2, max pen 6.0


def _run(rows, atr=ATR, of=None, cfg=CFG, last_closed=True):
    cs = from_rows(rows, 60, last_closed=last_closed)
    now = cs[-1].start + 60.0 if last_closed else cs[-1].start + 30.0
    cbt = {60: cs}
    levels = find_liquidity_levels(cbt, now, cfg, atr)
    return levels, detect_sweeps(cbt, levels, of or OrderFlowState(), now, cfg, atr), now


def _sell_level(levels):
    return [lv for lv in levels if lv.side == "sell_side" and abs(lv.price - 995) < 1e-9]


BASE = sweep_base_rows(5)  # swing low 995 at index 8, level formed by index 12


def test_swing_low_is_sell_side_level_equal_lows_stronger():
    levels, _, _ = _run(BASE)
    lv = _sell_level(levels)
    assert lv and lv[0].kind == "swing_low" and lv[0].touches == 1 and not lv[0].swept
    # a second swing low within 0.1*ATR makes equal lows
    rows = list(BASE) + [(999.0, 1000.0, 995.2, 999.0)] + [(1000.0, 1002.0, 998.0, 1001.0)] * 4
    levels2, _, _ = _run(rows)
    eq = [x for x in levels2 if x.kind == "equal_lows"]
    assert eq and eq[0].touches == 2 and eq[0].price == 995.0 and eq[0].strength > lv[0].strength


def test_prev_5m_and_15m_levels():
    cs5 = from_rows([(10, 12, 8, 11), (11, 13, 9, 12), (12, 12.5, 11, 12.2)], 300)
    cs5[-1].closed = False
    levels = find_liquidity_levels({300: cs5, 900: from_rows([(10, 20, 5, 11)], 900), 60: from_rows(BASE, 60)}, T0 + 10_000, CFG, 1.0)
    kinds = {x.kind: x.price for x in levels}
    assert kinds["prev_5m_high"] == 13 and kinds["prev_5m_low"] == 9
    assert kinds["prev_15m_high"] == 20 and kinds["prev_15m_low"] == 5


def test_bullish_sweep_confirmed_wick_reclaim():
    rows = BASE + [(997.0, 997.5, 993.0, 996.0)]  # pierces 995 by 2 (0.5 ATR), closes back above
    _, sw, _ = _run(rows)
    s = [x for x in sw if x.level_price == 995.0]
    assert len(s) == 1
    s = s[0]
    assert s.status == "confirmed" and s.direction == "bullish"
    assert s.extreme_price == 993.0 and s.reclaim_s == 60.0
    assert set(s.components) == {"magnitude", "reclaim_speed", "wick_ratio", "rel_volume", "orderflow", "level_strength"}
    assert all(0 <= v <= 1 for v in s.components.values())
    assert s.components["magnitude"] == 1.0 and s.components["reclaim_speed"] == 1.0
    assert 40 < s.quality <= 100


def test_bullish_sweep_pending_when_still_below():
    rows = BASE + [(997.0, 997.0, 993.0, 994.0)]
    _, sw, _ = _run(rows)
    s = [x for x in sw if x.level_price == 995.0][0]
    assert s.status == "pending" and s.quality > 0 and s.reclaim_s is None


def test_breakout_is_failed_not_reversal():
    rows = BASE + [(996.0, 996.0, 993.0, 994.0), (994.0, 995.0, 992.5, 993.0), (993.0, 994.0, 992.0, 993.0)]
    _, sw, _ = _run(rows)
    s = [x for x in sw if x.level_price == 995.0][0]
    assert s.status == "failed" and s.quality == 0.0


def test_late_reclaim_within_window_scores_lower_speed():
    rows = BASE + [(996.0, 996.0, 993.0, 994.0), (994.0, 995.0, 993.5, 994.5), (994.5, 997.0, 994.0, 996.0)]
    _, sw, _ = _run(rows)
    s = [x for x in sw if x.level_price == 995.0][0]
    assert s.status == "confirmed" and abs(s.components["reclaim_speed"] - (1 - 2 / 3)) < 1e-9
    assert s.reclaim_s == 180.0


def test_too_deep_is_failed_and_too_shallow_ignored():
    deep = BASE + [(997.0, 997.0, 980.0, 996.0)]  # 15 = 3.75 ATR > 1.5 ATR
    _, sw, _ = _run(deep)
    assert [x.status for x in sw if x.level_price == 995.0] == ["failed"]
    shallow = BASE + [(997.0, 997.0, 994.9, 996.0)]  # 0.1 < min 0.2
    _, sw2, _ = _run(shallow)
    assert not [x for x in sw2 if x.level_price == 995.0]


def test_close_below_before_sweep_makes_level_stale():
    rows = BASE + [(996.0, 996.0, 994.9, 994.9)] + [(995.0, 1000.0, 995.0, 999.0)] + [(997.0, 997.5, 993.0, 996.0)]
    _, sw, _ = _run(rows)
    assert not [x for x in sw if x.level_price == 995.0]


def test_forming_candle_reclaim_counts_and_does_not_fail():
    rows = BASE + [(996.0, 996.0, 993.0, 994.0), (994.0, 995.0, 992.5, 993.0), (993.0, 994.0, 992.0, 993.0)]
    # last candle still forming and below: pending, not failed (closed count = 2)
    _, sw, _ = _run(rows, last_closed=False)
    s = [x for x in sw if x.level_price == 995.0][0]
    assert s.status == "pending"
    rows2 = rows[:-1] + [(993.0, 996.5, 992.0, 996.0)]
    _, sw2, _ = _run(rows2, last_closed=False)
    assert [x.status for x in sw2 if x.level_price == 995.0] == ["confirmed"]


def test_bearish_mirror():
    rows = mirror_rows(BASE + [(997.0, 997.5, 993.0, 996.0)])
    levels, sw, _ = _run(rows)
    assert [lv for lv in levels if lv.side == "buy_side" and abs(lv.price - 1005) < 1e-9]
    s = [x for x in sw if abs(x.level_price - 1005) < 1e-9][0]
    assert s.direction == "bearish" and s.status == "confirmed" and s.extreme_price == 1007.0


def test_orderflow_confirmation_raises_quality():
    rows = BASE + [(997.0, 997.5, 993.0, 996.0)]
    _, plain, _ = _run(rows)
    of = OrderFlowState(obi=0.4, cvd_slope=5.0, buy_pressure=0.8, absorption="bullish", divergence="bullish")
    _, boosted, _ = _run(rows, of=of)
    q0 = [x for x in plain if x.level_price == 995.0][0]
    q1 = [x for x in boosted if x.level_price == 995.0][0]
    assert q1.components["orderflow"] > q0.components["orderflow"] and q1.quality > q0.quality


def test_sweep_memory_expiry():
    cs = from_rows(BASE + [(997.0, 997.5, 993.0, 996.0)], 60)
    now = cs[-1].start + 60 + 3600
    levels = find_liquidity_levels({60: cs}, now, CFG, ATR)
    assert detect_sweeps({60: cs}, levels, OrderFlowState(), now, CFG, ATR) == []


def test_disabled_and_zero_atr():
    cfg = LiquidityCfg(timeframes=[60], enabled=False)
    assert find_liquidity_levels({60: from_rows(BASE)}, T0, cfg, 4.0) == []
    assert find_liquidity_levels({60: from_rows(BASE)}, T0, CFG, 0.0) == []
