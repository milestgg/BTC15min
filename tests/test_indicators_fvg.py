from backend.core.config import FvgCfg
from backend.indicators.fvg import detect_fvgs
from tests.analysis_helpers import T0, from_rows

CFG = FvgCfg()


def _bull_rows():
    # c1 high 100, c3 low 102 -> bullish gap [100, 102]
    return [(98, 100, 97, 99), (99, 104, 99, 103), (103, 106, 102, 105)]


def test_bullish_fvg_detected_with_geometry_and_id():
    cs = from_rows(_bull_rows(), 60)
    g = detect_fvgs(cs, 60, price=105.0, cfg=CFG, atr=10.0, include_inactive=True)
    assert len(g) == 1
    f = g[0]
    assert (f.direction, f.bottom, f.top, f.size) == ("bullish", 100.0, 102.0, 2.0)
    assert f.id == f"60-{T0 + 120}-bullish" and f.created_ts == T0 + 120
    assert f.fill_pct == 0 and f.active and not f.invalidated
    assert f.distance == 101.0 - 105.0


def test_bearish_fvg_detected():
    rows = [(104, 105, 102, 103), (103, 103, 98, 99), (99, 100, 96, 97)]  # c3.high 100 < c1.low 102
    f = detect_fvgs(from_rows(rows), 60, 97.0, CFG, 10.0, include_inactive=True)
    assert len(f) == 1 and f[0].direction == "bearish"
    assert (f[0].bottom, f[0].top) == (100.0, 102.0)


def test_min_size_filter():
    rows = [(98, 100, 97, 99), (99, 104, 99, 103), (103, 106, 100.2, 105)]  # gap 0.2
    assert detect_fvgs(from_rows(rows), 60, 105.0, CFG, atr=10.0) == []  # min 0.5
    assert len(detect_fvgs(from_rows(rows), 60, 105.0, CFG, atr=1.0)) == 1  # min 0.05


def test_partial_fill_then_full_fill_not_invalidated():
    rows = _bull_rows() + [(105, 106, 101.2, 105)]  # dips to 101.2 -> 40 % filled
    f = detect_fvgs(from_rows(rows), 60, 105.0, CFG, 10.0)[0]
    assert abs(f.fill_pct - 40.0) < 1e-9 and f.active and f.age_bars == 1
    rows.append((105, 106, 99.9, 100.5))  # trades through bottom but closes inside/above bottom
    g = detect_fvgs(from_rows(rows), 60, 105.0, CFG, 10.0, include_inactive=True)[0]
    assert g.fill_pct == 100.0 and not g.invalidated and not g.active
    assert detect_fvgs(from_rows(rows), 60, 105.0, CFG, 10.0) == []


def test_invalidation_when_close_through():
    rows = _bull_rows() + [(105, 105, 98, 99)]  # closes below bottom 100
    g = detect_fvgs(from_rows(rows), 60, 99.0, CFG, 10.0, include_inactive=True)[0]
    assert g.invalidated and not g.active and g.fill_pct == 100.0


def test_bearish_fill_goes_up():
    rows = [(104, 105, 102, 103), (103, 103, 98, 99), (99, 100, 96, 97), (97, 101, 97, 97.5)]  # reaches 101 -> 50 %
    g = detect_fvgs(from_rows(rows), 60, 97.5, CFG, 10.0)[0]
    assert abs(g.fill_pct - 50.0) < 1e-9


def test_max_age_makes_inactive():
    cfg = FvgCfg(max_age_bars=3)
    rows = _bull_rows() + [(105, 106, 104, 105)] * 5
    assert detect_fvgs(from_rows(rows), 60, 105.0, cfg, 10.0) == []
    assert len(detect_fvgs(from_rows(rows), 60, 105.0, cfg, 10.0, include_inactive=True)) == 1


def test_forming_candle_not_used_for_detection_but_counts_for_fill():
    rows = _bull_rows()
    cs = from_rows(rows + [(105, 106, 101.0, 105)], 60, last_closed=False)  # forming candle dips to 101
    g = detect_fvgs(cs, 60, 105.0, CFG, 10.0)[0]
    assert abs(g.fill_pct - 50.0) < 1e-9
    # a gap made only by the forming candle is not detected
    cs2 = from_rows([(98, 100, 97, 99), (99, 104, 99, 103), (103, 106, 102, 105)], 60, last_closed=False)
    assert detect_fvgs(cs2, 60, 105.0, CFG, 10.0) == []
