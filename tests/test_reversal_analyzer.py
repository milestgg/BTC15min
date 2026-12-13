import time

import numpy as np
import pytest

from backend.core.config import Settings
from backend.core.models import AnalysisSnapshot, Candle, to_jsonable
from backend.indicators.liquidity import detect_sweeps, find_liquidity_levels
from backend.reversal_engine.analyzer import Analyzer
from tests.analysis_helpers import T0, from_rows, make_book, make_trades, random_walk_candles, sweep_base_rows

NOW = float(T0 + 20 * 3600 + 33)
SIZES = {1: 1800, 5: 1440, 15: 960, 60: 720, 300: 600, 900: 400}


@pytest.fixture(scope="module")
def history():
    return random_walk_candles(SIZES, int(NOW), seed=3)


def test_no_history_returns_valid_weak_snapshot():
    a = Analyzer(Settings())
    snap = a.run({}, [], None, 100_000.0, NOW, True, [])
    assert isinstance(snap, AnalysisSnapshot)
    assert snap.bullish.score == 0 and snap.bearish.score == 0
    assert snap.bullish.classification == "Weak"
    assert snap.zones == [] and snap.targets_up == [] and snap.regime == "range"
    assert all(f.reasons for f in snap.bullish.factors)
    to_jsonable(snap)


def test_tiny_history_and_forming_candles_do_not_raise():
    a = Analyzer(Settings())
    cs = from_rows([(100, 101, 99, 100)] * 4, 60, last_closed=False)
    snap = a.run({60: cs, 15: cs[:2]}, [], None, 100.0, NOW, True, [], strike=100.0)
    assert snap.bullish is not None and snap.bearish is not None
    assert snap.bullish.score <= 100
    snap0 = a.run({60: []}, [], None, 0.0, NOW, True, [])
    assert snap0.bullish is not None


def test_stale_data_gives_zero_scores_with_reasons(history):
    a = Analyzer(Settings())
    snap = a.run(history, make_trades(NOW, 500, 300), make_book(ts=NOW), history[60][-1].close, NOW, False, ["coinbase_trades stale 9s"])
    assert snap.bullish.score == 0 and snap.bearish.score == 0
    assert "coinbase_trades stale 9s" in snap.bullish.penalties[0].reason


def test_full_run_structure_and_strike_fields(history):
    a = Analyzer(Settings())
    price = history[60][-1].close
    strike = price + 150.0
    snap = a.run(history, make_trades(NOW, 3000, 600), make_book(mid=price, ts=NOW, wall_at=8), price, NOW, True, [], strike=strike)
    s = Settings()
    assert set(snap.indicators) == set(s.indicators.timeframes)
    ind = snap.indicators[60]
    assert ind.atr and ind.atr > 0 and ind.rsi is not None and ind.ema9 and ind.ema21
    assert ind.vwap is None  # Coinbase VWAP never becomes a BRTI price    assert ind.realized_vol_annual and ind.volume_z is not None
    assert set(snap.structure) == set(s.structure.context_timeframes) | set(s.structure.confirm_timeframes)
    assert snap.regime in ("trending_up", "trending_down", "range", "volatile")
    assert 0 <= snap.bullish.score <= 100 and 0 <= snap.bearish.score <= 100
    assert len(snap.zones) <= s.levels.max_zones
    if snap.nearest_support:
        assert snap.nearest_support.mid <= price
    if snap.nearest_resistance:
        assert snap.nearest_resistance.mid > price
    if snap.nearest_resistance_to_strike:
        assert snap.nearest_resistance_to_strike.mid > strike
    if snap.nearest_support_to_strike:
        assert snap.nearest_support_to_strike.mid <= strike
    ups = [t["price"] for t in snap.targets_up]
    downs = [t["price"] for t in snap.targets_down]
    assert ups == sorted(ups) and all(p > price for p in ups)
    assert downs == sorted(downs, reverse=True) and all(p < price for p in downs)
    for t in snap.targets_up + snap.targets_down:
        assert set(t) == {"price", "source", "label"} and t["source"] in ("fvg", "zone", "liquidity")
    to_jsonable(snap)


def test_deterministic_and_no_mutation(history):
    price = history[60][-1].close
    tr = make_trades(NOW, 1000, 300)
    bk = make_book(mid=price, ts=NOW)
    r1 = Analyzer(Settings()).run(history, tr, bk, price, NOW, True, [])
    r2 = Analyzer(Settings()).run(history, tr, bk, price, NOW, True, [])
    assert to_jsonable(r1) == to_jsonable(r2)


def test_constructed_bullish_sweep_flows_through_analyzer():
    """A confirmed sweep of an equal-lows pool on the 60s chart gives the bullish score sweep points."""
    rows = sweep_base_rows(5) + [(997.0, 997.5, 993.0, 996.0)]
    cs = from_rows(rows, 60)
    now = float(cs[-1].start + 60)
    snap = Analyzer(Settings()).run({60: cs}, [], None, 996.0, now, True, [])
    sw = [f for f in snap.bullish.factors if f.factor == "sweep"][0]
    assert any(s.status == "confirmed" and s.direction == "bullish" for s in snap.sweeps)
    assert sw.points > 0 and "reclaimed" in sw.reasons[0]
    assert [f for f in snap.bearish.factors if f.factor == "sweep"][0].points == 0


def test_performance_realistic_history(history):
    a = Analyzer(Settings())
    price = history[60][-1].close
    trades = make_trades(NOW, 6000, 600)
    book = make_book(mid=price, ts=NOW, wall_at=12)
    a.run(history, trades, book, price, NOW, True, [])  # warm-up (imports/caches)
    times = []
    for _ in range(10):
        t = time.perf_counter()
        a.run(history, trades, book, price, NOW, True, [], strike=price)
        times.append((time.perf_counter() - t) * 1000)
    med = float(np.median(times))
    print(f"Analyzer.run median {med:.1f} ms, max {max(times):.1f} ms")
    assert med < 50.0, times


def test_levels_come_out_in_brti_space_and_coinbase_only_feeds_flow(history):
    """BRTI candles (+23 vs the Coinbase candles) drive every level; Coinbase volume/trades only drive flow scores."""
    import copy

    shift = 23.0
    brti = {tf: [Candle(c.start, c.interval, c.open + shift, c.high + shift, c.low + shift, c.close + shift, 0.0, 0.0, 0.0, 1, c.closed) for c in cs]
            for tf, cs in history.items()}
    price = history[60][-1].close + shift
    cfg = Settings().merged({"levels": {"round_number_steps": []}})  # round numbers are absolute prices, not shifted
    a = Analyzer(cfg)
    trades = make_trades(NOW, 3000, 600)
    snap = a.run(brti, trades, make_book(mid=price - shift, ts=NOW, wall_at=8), price, NOW, True, [], strike=price + 50.0,
                 flow_candles=history, wall_offset=shift)
    assert snap.price == price
    # the same analysis on Coinbase-space candles gives exactly the levels shifted by the difference (nothing is basis-adjusted)
    b = Analyzer(cfg)
    base = b.run(copy.deepcopy(history), trades, make_book(mid=price - shift, ts=NOW, wall_at=8), price - shift, NOW, True, [],
                 strike=price + 50.0 - shift)
    zs = {round(z.low - shift, 4) for z in snap.zones if not {"round", "book_wall"} & set(z.sources)}
    zb = {round(z.low, 4) for z in base.zones if not {"round", "book_wall"} & set(z.sources)}
    assert zs and zs == zb
    assert [round(l.price - shift, 4) for l in snap.liquidity_levels] == [round(l.price, 4) for l in base.liquidity_levels]
    assert snap.indicators[60].atr == pytest.approx(base.indicators[60].atr)
    # volume z-score comes from the Coinbase candles even though BRTI candles carry no volume
    assert snap.indicators[60].volume_z is not None
    assert not any("book_wall" in z.sources for z in snap.zones)  # default: book walls never become levels
    for t in snap.targets_up:
        assert t["price"] > price
