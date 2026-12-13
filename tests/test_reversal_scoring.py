import numpy as np
import pytest

from backend.core.config import ReversalCfg
from backend.core.models import (
    FVG, IndicatorState, OrderFlowState, StructureEvent, StructureState, SwingPoint, Sweep, Zone,
)
from backend.reversal_engine.scoring import ReversalContext, TfSeries, classify, score_reversal

NOW = 1_700_000_000.0
PRICE = 100_000.0
ATR = 40.0
CFG = ReversalCfg()


def ctx(**kw) -> ReversalContext:
    base = dict(now=NOW, price=PRICE, atr=ATR)
    base.update(kw)
    return ReversalContext(**base)


def sweep(status="confirmed", q=80.0, direction="bullish", age=5.0, **kw):
    d = dict(ts=NOW - age, direction=direction, level_price=99_812.0, level_kind="equal_lows",
             extreme_price=99_778.0, timeframe=15, status=status, quality=q, reclaim_s=6.0, level_touches=2)
    d.update(kw)
    return Sweep(**d)


def pts(score, name):
    return next(f for f in score.factors if f.factor == name)


def test_classify_bands():
    for v, c in [(0, "Weak"), (39.99, "Weak"), (40, "Developing"), (59.99, "Developing"), (60, "Moderate"),
                 (74.99, "Moderate"), (75, "Strong"), (89.99, "Strong"), (90, "Very strong"), (100, "Very strong")]:
        assert classify(v) == c


def test_sweep_factor_points_and_reason_text():
    sc = score_reversal("bullish", ctx(sweeps=[sweep()]), CFG)
    f = pts(sc, "sweep")
    fresh = 1 - 0.4 * 5 / 600
    assert f.points == pytest.approx(25 * 0.8 * fresh)
    assert f.max_points == 25 and f.enabled
    r = f.reasons[0]
    assert "Sell-side liquidity at 99,812" in r and "equal lows, 2 touches" in r and "$34" in r and "reclaimed in 6s" in r
    assert sc.raw_score == pytest.approx(f.points)  # only factor with points
    assert sc.score == pytest.approx(f.points)
    assert "Bullish" in sc.thesis


def test_wrong_direction_sweep_scores_zero():
    sc = score_reversal("bearish", ctx(sweeps=[sweep()]), CFG)
    assert pts(sc, "sweep").points == 0


def test_pending_sweep_capped_and_penalised():
    sc = score_reversal("bullish", ctx(sweeps=[sweep("pending", q=100.0)]), CFG)
    assert pts(sc, "sweep").points == pytest.approx(25 * 0.4)
    pen = {p.name: p for p in sc.penalties}
    assert "unconfirmed_sweep" in pen and pen["unconfirmed_sweep"].points == pytest.approx(8.0)  # 8 * (0.5 + 0.5)
    assert sc.score == pytest.approx(max(0.0, 10.0 - 8.0))


def test_failed_sweep_scores_zero_with_reason():
    sc = score_reversal("bullish", ctx(sweeps=[sweep("failed", q=0.0)]), CFG)
    f = pts(sc, "sweep")
    assert f.points == 0 and "breakout" in f.reasons[0]


def test_sr_factor_scales_with_strength_and_proximity():
    z = Zone(kind="support", low=99_960.0, high=99_990.0, strength=80.0, touches=3, sources=["swing", "volume_node"])
    sc = score_reversal("bullish", ctx(zones=[z]), CFG)
    dist = PRICE - 99_990.0  # 10 -> 0.25 ATR; prox 0.5 ATR=20 -> pf 0.5
    assert pts(sc, "sr").points == pytest.approx(15 * 0.8 * 0.5)
    inside = Zone(kind="support", low=99_980.0, high=100_010.0, strength=80.0)
    assert pts(score_reversal("bullish", ctx(zones=[inside]), CFG), "sr").points == pytest.approx(12.0)
    far = Zone(kind="support", low=99_000.0, high=99_010.0, strength=100.0)
    assert pts(score_reversal("bullish", ctx(zones=[far]), CFG), "sr").points == 0
    res = Zone(kind="resistance", low=100_010.0, high=100_020.0, strength=80.0)
    assert pts(score_reversal("bearish", ctx(zones=[res]), CFG), "sr").points == pytest.approx(15 * 0.8 * 0.5)


def _strong_flow():
    return OrderFlowState(obi=0.5, cvd_slope=3.0, cvd_slope_prev=-3.0, aggressive_buy_vol=10.0, aggressive_sell_vol=2.0,
                          aggressive_buy_vol_prev=2.0, aggressive_sell_vol_prev=10.0, buy_pressure=0.83,
                          divergence="bullish", absorption="bullish", volume_spike=True, volume_z=3.0, rel_volume=3.0)


def test_correlation_cap_scales_members_and_adds_reason():
    c = ctx(orderflow=_strong_flow(), recent_low=PRICE - 5)
    sc = score_reversal("bullish", c, CFG)
    o, v = pts(sc, "orderflow"), pts(sc, "volume_absorption")
    assert o.points + v.points == pytest.approx(20.0)
    assert any("Capped" in r for r in o.reasons) and any("Capped" in r for r in v.reasons)
    # uncapped values are larger
    nocap = ReversalCfg(correlation_groups=[])
    sc2 = score_reversal("bullish", c, nocap)
    assert pts(sc2, "orderflow").points + pts(sc2, "volume_absorption").points > 20.0
    assert o.points / v.points == pytest.approx(pts(sc2, "orderflow").points / pts(sc2, "volume_absorption").points)
    assert sc.raw_score == pytest.approx(sum(f.points for f in sc.factors))


def test_factor_points_never_exceed_weight():
    z = Zone(kind="support", low=99_980.0, high=100_010.0, strength=100.0)
    sc = score_reversal("bullish", ctx(sweeps=[sweep(q=100.0)], zones=[z], orderflow=_strong_flow(), recent_low=PRICE), CFG)
    for f in sc.factors:
        assert 0 <= f.points <= f.max_points + 1e-9
    assert 0 <= sc.score <= 100


def test_disabled_factor_scores_zero_and_flagged():
    cfg = ReversalCfg(enabled={**ReversalCfg().enabled, "sweep": False})
    sc = score_reversal("bullish", ctx(sweeps=[sweep(q=100.0)]), cfg)
    f = pts(sc, "sweep")
    assert f.points == 0 and f.enabled is False
    assert sc.score == 0
    # disabled sweep also removes its unconfirmed penalty
    sc2 = score_reversal("bullish", ctx(sweeps=[sweep("pending")]), cfg)
    assert not [p for p in sc2.penalties if p.name == "unconfirmed_sweep"]


def test_stale_data_zeroes_score_and_lists_reasons():
    sc = score_reversal("bullish", ctx(sweeps=[sweep(q=100.0)], data_ok=False, stale_reasons=["coinbase_l2 stale 12s"]), CFG)
    assert sc.score == 0.0 and sc.classification == "Weak"
    p = [x for x in sc.penalties if x.name == "stale_data"]
    assert p and "coinbase_l2 stale 12s" in p[0].reason and p[0].points == 100
    assert sc.raw_score > 0
    assert "stale" in sc.thesis.lower()


def test_low_volume_penalty_math():
    of = OrderFlowState(volume_z=-2.0)
    sc = score_reversal("bullish", ctx(sweeps=[sweep(q=100.0)], orderflow=of), CFG)
    p = {x.name: x for x in sc.penalties}["low_volume"]
    assert p.points == pytest.approx(6 * min(1.0, 0.4 + 0.6 * (1.0 / 1.5)))
    ok = score_reversal("bullish", ctx(orderflow=OrderFlowState(volume_z=0.0)), CFG)
    assert not [x for x in ok.penalties if x.name == "low_volume"]


def test_nearby_opposing_level_penalty():
    res = Zone(kind="resistance", low=PRICE + 8, high=PRICE + 20, strength=80.0)
    sc = score_reversal("bullish", ctx(zones=[res]), CFG)
    p = {x.name: x for x in sc.penalties}["nearby_opposing_level"]
    dist = 8.0
    assert p.points == pytest.approx(8 * 1.0 * (1 - 0.5 * dist / 20.0))
    far = Zone(kind="resistance", low=PRICE + 100, high=PRICE + 110, strength=90.0)
    assert not [x for x in score_reversal("bullish", ctx(zones=[far]), CFG).penalties if x.name == "nearby_opposing_level"]


def _state(tf, trend, **kw):
    return StructureState(timeframe=tf, trend=trend, **kw)


def test_conflicting_timeframes_penalty_and_flip_relief():
    st = {300: _state(300, "bearish"), 900: _state(900, "bearish"), 15: _state(15, "range"), 60: _state(60, "range")}
    sc = score_reversal("bullish", ctx(structure=st), CFG)
    assert {p.name: p for p in sc.penalties}["conflicting_timeframes"].points == pytest.approx(8.0)
    flipped = dict(st)
    flipped[60] = _state(60, "bullish")
    sc2 = score_reversal("bullish", ctx(structure=flipped), CFG)
    assert not [p for p in sc2.penalties if p.name == "conflicting_timeframes"]
    half = {300: _state(300, "bearish"), 900: _state(900, "range"), 15: _state(15, "range"), 60: _state(60, "range")}
    assert {p.name: p for p in score_reversal("bullish", ctx(structure=half), CFG).penalties}["conflicting_timeframes"].points == pytest.approx(4.0)


def test_structure_choch_and_higher_low():
    ev = StructureEvent(ts=NOW - 120, kind="CHoCH", direction="bullish", price=99_950.0, timeframe=60)
    sw = [SwingPoint(NOW - 600, 99_800.0, "low", "LL", 60, NOW - 400), SwingPoint(NOW - 300, 99_850.0, "low", "HL", 60, NOW - 100)]
    st = {60: _state(60, "range", events=[ev], swings=sw)}
    sc = score_reversal("bullish", ctx(structure=st), CFG)
    f = pts(sc, "structure")
    assert f.points > 5 and any("CHoCH" in r for r in f.reasons) and any("higher low" in r for r in f.reasons)
    assert pts(score_reversal("bearish", ctx(structure=st), CFG), "structure").points == 0


def test_orderflow_factor_reasons_have_numbers():
    sc = score_reversal("bullish", ctx(orderflow=_strong_flow()), CFG)
    f = pts(sc, "orderflow")
    txt = " ".join(f.reasons)
    assert "+0.50" in txt and "CVD slope" in txt and "divergence" in txt
    assert f.points > 10


def test_fvg_target_and_reaction():
    tgt = FVG(id="60-1-bearish", direction="bearish", timeframe=60, top=PRICE + 90, bottom=PRICE + 60, created_ts=NOW - 300,
              size=30, age_bars=5, fill_pct=0.0, active=True, invalidated=False, distance=PRICE + 75 - PRICE)
    sc = score_reversal("bullish", ctx(fvgs=[tgt]), CFG)
    assert pts(sc, "fvg").points > 1 and "draw" in pts(sc, "fvg").reasons[0]
    rea = FVG(id="60-2-bullish", direction="bullish", timeframe=60, top=PRICE - 10, bottom=PRICE - 50, created_ts=NOW - 300,
              size=40, age_bars=5, fill_pct=60.0, active=True, invalidated=False, distance=-30)
    sc2 = score_reversal("bullish", ctx(fvgs=[rea]), CFG)
    assert pts(sc2, "fvg").points > 3 and "Reacting" in pts(sc2, "fvg").reasons[0]
    assert pts(score_reversal("bullish", ctx(fvgs=[]), CFG), "fvg").points == 0


def _series(closes, lows=None, highs=None):
    n = len(closes)
    from backend.indicators import basic
    c = np.array(closes, dtype=float)
    return TfSeries(close=c, high=np.array(highs if highs is not None else c + 1), low=np.array(lows if lows is not None else c - 1),
                    rsi=basic.rsi(c, 14), ema_fast=basic.ema(c, 9), ema_slow=basic.ema(c, 21))


def test_momentum_rsi_exhaustion_and_curl():
    closes = list(np.linspace(100, 70, 30)) + [70.5, 71.5, 73.0, 75.0]
    s = _series(closes)
    sc = score_reversal("bullish", ctx(series={60: s}, confirm_tfs=[60]), CFG)
    f = pts(sc, "momentum")
    assert f.points > 0 and any("RSI" in r for r in f.reasons)
    flat = _series([100.0] * 40)
    assert pts(score_reversal("bullish", ctx(series={60: flat}, confirm_tfs=[60]), CFG), "momentum").points == 0


def test_opposing_momentum_penalty():
    closes = list(np.linspace(110, 100, 40))
    s = _series(closes)
    ind = IndicatorState(timeframe=300, atr=1.0)
    sc = score_reversal("bullish", ctx(series={300: s}, indicators={300: ind}, context_tfs=[300]), CFG)
    p = {x.name: x for x in sc.penalties}.get("opposing_momentum")
    assert p is not None and 0 < p.points <= 10
    assert not [x for x in score_reversal("bearish", ctx(series={300: s}, indicators={300: ind}, context_tfs=[300]), CFG).penalties
                if x.name == "opposing_momentum"]


def test_score_clamped_and_empty_context_is_weak_with_reasons():
    sc = score_reversal("bullish", ctx(), CFG)
    assert sc.score == 0 and sc.classification == "Weak"
    assert all(f.reasons for f in sc.factors)
    assert sc.thesis
