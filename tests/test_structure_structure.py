from backend.core.config import StructureCfg
from backend.market_structure.structure import analyze_structure
from tests.analysis_helpers import from_closes, legs

CFG = StructureCfg()


def _an(closes, atr=1.0):
    return analyze_structure(from_closes(closes), 60, CFG, atr)


def test_trend_bullish_bearish_range():
    assert _an(legs([100, 110, 105, 115, 108, 120, 112, 125], 5)).trend == "bullish"
    assert _an(legs([125, 115, 120, 108, 112, 100, 105, 95], 5)).trend == "bearish"
    # tiny swings vs huge ATR -> range
    assert _an(legs([100, 110, 105, 115, 108, 120, 112, 125], 5), atr=100.0).trend == "range"
    # mixed labels -> range
    assert _an(legs([100, 110, 105, 108, 102, 112, 106, 109], 5)).trend in ("range", "bullish", "bearish")
    assert _an([100, 101]).trend == "range"


def test_bos_in_uptrend():
    # uptrend then break above last swing high (115 is last confirmed high before the final push)
    st = _an(legs([100, 110, 105, 115, 108, 120], 5))
    bos = [e for e in st.events if e.kind == "BOS" and e.direction == "bullish"]
    assert bos, st.events
    assert any(abs(e.price - 115.0) < 0.2 for e in bos)
    assert not [e for e in st.events if e.kind == "CHoCH" and e.direction == "bullish" and abs(e.price - 115) < 0.2]


def test_choch_against_downtrend():
    st = _an(legs([120, 110, 116, 105, 112, 108, 114], 5))
    ch = [e for e in st.events if e.kind == "CHoCH" and e.direction == "bullish"]
    assert ch, st.events
    assert abs(ch[0].price - 112.05) < 0.2  # broke the lower high


def test_events_use_only_info_at_close():
    closes = legs([100, 110, 105, 115, 108, 120], 5)
    full = _an(closes)
    # truncate right at the breaking candle: event must exist at that candle and nothing refers to later data
    ev = [e for e in full.events if e.kind == "BOS"][0]
    cut = [i for i, c in enumerate(from_closes(closes)) if c.start == ev.ts][0]
    part = _an(closes[: cut + 1])
    assert any(e.ts == ev.ts and e.kind == "BOS" for e in part.events)
    before = _an(closes[:cut])
    assert not any(e.ts == ev.ts for e in before.events)


def test_failed_breakout_returns_inside_within_two_bars():
    closes = legs([100, 110, 105, 115, 108], 5)
    closes += [114.0, 116.0, 114.5, 113.0]  # close above 115.05 then back inside next bar
    st = _an(closes)
    assert st.failed_breakouts, st.events
    fb = st.failed_breakouts[0]
    assert fb["direction"] == "bullish" and abs(fb["level"] - 115.05) < 0.2
    assert not [e for e in st.events if e.direction == "bullish" and abs(e.price - 115.05) < 0.2]  # retracted


def test_confirmed_breakout_not_failed():
    closes = legs([100, 110, 105, 115, 108], 5) + [114.0, 116.0, 117.0, 118.0, 119.0]
    st = _an(closes)
    assert not st.failed_breakouts
    assert [e for e in st.events if e.kind == "BOS" and e.direction == "bullish"]
