"""Market structure: trend, BOS / CHoCH and failed breakouts from confirmed swings."""

from __future__ import annotations

from typing import Optional, Sequence

from backend.core.config import StructureCfg
from backend.core.models import Candle, StructureEvent, StructureState, SwingPoint
from backend.market_structure.swings import detect_swings

MAX_BARS = 500
FAIL_BARS = 2


def swing_trend(highs: Sequence[SwingPoint], lows: Sequence[SwingPoint], atr: Optional[float], range_threshold_atr: float) -> str:
    """bullish = HH + HL, bearish = LH + LL, else range (also range when the swing span is tiny)."""
    if len(highs) < 2 or len(lows) < 2:
        return "range"
    hl, ll = highs[-1].label, lows[-1].label
    if hl == "HH" and ll == "HL":
        trend = "bullish"
    elif hl == "LH" and ll == "LL":
        trend = "bearish"
    else:
        return "range"
    if atr and atr > 0:
        span = max(h.price for h in highs[-2:]) - min(l.price for l in lows[-2:])
        if span < range_threshold_atr * atr:
            return "range"
    return trend


def analyze_structure(candles: Sequence[Candle], timeframe: int, cfg: StructureCfg, atr: float) -> StructureState:
    """Structure on closed candles only; every event uses only information available at that candle's close.

    * swing confirmed at ``confirmed_ts`` (close of its last confirmation bar) - never earlier.
    * BOS: close beyond the last active swing in the direction of the prevailing trend.
    * CHoCH: close beyond the last active swing against the prevailing trend.
      The prevailing trend starts from the swing labels and afterwards follows the last BOS/CHoCH.
    * failed breakout: a break whose close returns back inside within 2 bars; the BOS/CHoCH event is then
      retracted (removed from `events`) and recorded in `failed_breakouts`.
    Event `ts` is the start time of the breaking candle.
    """
    cs = [c for c in candles if c.closed][-MAX_BARS:]
    state = StructureState(timeframe=timeframe, trend="range")
    if not cfg.enabled or len(cs) < cfg.swing_left + cfg.swing_right + 1:
        return state
    atr_v = atr if atr and atr > 0 else None
    swings = detect_swings(cs, cfg.swing_left, cfg.swing_right, timeframe)
    state.swings = swings[-40:]
    if not swings:
        return state

    highs: list[SwingPoint] = []
    lows: list[SwingPoint] = []
    active_high: Optional[SwingPoint] = None
    active_low: Optional[SwingPoint] = None
    ref_trend: Optional[str] = None  # prevailing trend used to classify breaks
    events: list[StructureEvent] = []
    failed: list[dict] = []
    pending: list[dict] = []
    p = 0
    for j, c in enumerate(cs):
        end_j = c.start + c.interval
        while p < len(swings) and swings[p].confirmed_ts <= end_j:
            s = swings[p]
            p += 1
            if s.kind == "high":
                highs.append(s)
                active_high = s
            else:
                lows.append(s)
                active_low = s
            if ref_trend is None:
                t = swing_trend(highs, lows, atr_v, cfg.range_threshold_atr)
                if t != "range":
                    ref_trend = t
        # failed-breakout check on earlier breaks
        for item in list(pending):
            age = j - item["j"]
            if age > FAIL_BARS:
                pending.remove(item)
                continue
            inside = c.close <= item["level"] if item["dir"] == "bullish" else c.close >= item["level"]
            if inside:
                pending.remove(item)
                if item["event"] in events:
                    events.remove(item["event"])
                ref_trend = item["prev_ref"]
                if item["dir"] == "bullish" and active_high is None:
                    active_high = item["swing"]
                if item["dir"] == "bearish" and active_low is None:
                    active_low = item["swing"]
                failed.append(
                    {"ts": item["ts"], "level": item["level"], "direction": item["dir"],
                     "returned_ts": float(c.start), "bars": age}
                )
        # new breaks (close beyond the last active swing)
        if active_high is not None and c.close > active_high.price:
            kind = "CHoCH" if ref_trend == "bearish" else "BOS"
            ev = StructureEvent(ts=float(c.start), kind=kind, direction="bullish", price=active_high.price, timeframe=timeframe)
            events.append(ev)
            pending.append({"j": j, "level": active_high.price, "dir": "bullish", "event": ev, "ts": float(c.start),
                            "prev_ref": ref_trend, "swing": active_high})
            ref_trend = "bullish"
            active_high = None
        elif active_low is not None and c.close < active_low.price:
            kind = "CHoCH" if ref_trend == "bullish" else "BOS"
            ev = StructureEvent(ts=float(c.start), kind=kind, direction="bearish", price=active_low.price, timeframe=timeframe)
            events.append(ev)
            pending.append({"j": j, "level": active_low.price, "dir": "bearish", "event": ev, "ts": float(c.start),
                            "prev_ref": ref_trend, "swing": active_low})
            ref_trend = "bearish"
            active_low = None

    state.trend = swing_trend(highs, lows, atr_v, cfg.range_threshold_atr)  # type: ignore[assignment]
    state.events = events[-30:]
    state.failed_breakouts = failed[-10:]
    return state


def recent_event(state: Optional[StructureState], direction: str, now: float, max_age_bars: int, kinds: tuple[str, ...] = ("CHoCH", "BOS")) -> Optional[StructureEvent]:
    """Most recent event of `kinds` in `direction` no older than `max_age_bars` bars (measured from candle close)."""
    if state is None:
        return None
    for ev in reversed(state.events):
        if ev.direction == direction and ev.kind in kinds:
            age = now - (ev.ts + state.timeframe)
            return ev if age <= max_age_bars * state.timeframe else None
    return None
