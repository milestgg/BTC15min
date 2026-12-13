from backend.market_structure.swings import detect_swings
from tests.analysis_helpers import T0, from_closes, legs


def test_swing_requires_right_bars_no_lookahead():
    cs = from_closes(legs([100, 110, 105, 115, 108, 120, 112], 5))
    peak_i = 5  # close 110 at index 5
    # right=3: need candles up to index peak_i+3 closed
    early = detect_swings(cs[: peak_i + 3], 3, 3, 60)
    assert not any(s.kind == "high" and s.price > 110 for s in early)
    assert early == [] or all(s.ts != cs[peak_i].start for s in early)
    on_time = detect_swings(cs[: peak_i + 4], 3, 3, 60)
    hi = [s for s in on_time if s.kind == "high"]
    assert len(hi) == 1 and hi[0].ts == cs[peak_i].start
    assert hi[0].confirmed_ts == cs[peak_i].start + 4 * 60 == cs[peak_i + 3].start + 60


def test_forming_candle_ignored():
    cs = from_closes(legs([100, 110, 105], 5))
    cs[-1].closed = False
    full = from_closes(legs([100, 110, 105], 5))
    a = detect_swings(cs, 3, 3, 60)
    b = detect_swings(full, 3, 3, 60)
    assert len(a) <= len(b)
    assert all(s.confirmed_ts <= cs[-2].start + 60 for s in a)


def test_labels_hh_hl_lh_ll():
    cs = from_closes(legs([100, 110, 105, 115, 108, 120, 112, 125], 5))
    sw = detect_swings(cs, 3, 3, 60)
    highs = [s for s in sw if s.kind == "high"]
    lows = [s for s in sw if s.kind == "low"]
    assert [s.label for s in highs] == ["", "HH", "HH"]
    assert [s.label for s in lows] == ["", "HL", "HL"]
    cs2 = from_closes(legs([120, 110, 116, 105, 112, 100, 108], 5))
    sw2 = detect_swings(cs2, 3, 3, 60)
    assert [s.label for s in sw2 if s.kind == "high"] == ["", "LH"]
    assert [s.label for s in sw2 if s.kind == "low"] == ["", "LL", "LL"]


def test_flat_top_yields_single_swing():
    rows = from_closes([100, 101, 102, 103, 110, 110, 103, 102, 101, 100], pad=0.0)
    for c in rows:
        c.high = max(c.open, c.close)
        c.low = min(c.open, c.close)
    highs = [s for s in detect_swings(rows, 3, 3, 60) if s.kind == "high"]
    assert len(highs) == 1 and highs[0].price == 110
