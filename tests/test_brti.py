"""Official BRTI data: parsing, rolling-average math, settlement window from raw prints, source handling, replay, engine integration."""

from __future__ import annotations

import asyncio
import json
import math
import random
from dataclasses import replace

import pytest

from backend.core.clock import SimClock
from backend.core.config import PricingCfg
from backend.ingestion.brti_feed import BrtiRestFeed, MockBrtiFeed, parse_cfb_message, parse_live_data, round2
from backend.ingestion.hub import MarketDataHub
from backend.pricing.reference import settlement_from_prints, window_observed
from tests.engine_helpers import BASE, OFFSET, build_engine, make_settings, make_tmpdir, mk_market, refresh_feeds, rm


@pytest.fixture()
def tmp():
    d = make_tmpdir()
    yield d
    rm(d)


# --------------------------------------------------------------------------- synthetic BRTI path
def brti_path(lo: int, hi: int, seed: int = 3) -> dict[int, float]:
    rng = random.Random(seed)
    px, out = 48_000.0, {}
    for s in range(lo, hi + 1):
        px += rng.gauss(0, 2.0)
        out[s] = px
    return out


def rolling_avg(path: dict[int, float], lo: int, hi: int) -> dict[int, float]:
    """Official live_data convention: value at t = mean of BRTI stamped t-59 .. t."""
    return {t: sum(path[s] for s in range(t - 59, t + 1)) / 60.0 for t in range(lo, hi + 1)}


# --------------------------------------------------------------------------- parsing
LIVE_DATA = {
    "live_data": {
        "type": "cfb_btc",
        "details": {
            "coin": "BTC",
            "event_ticker": "KXBTC15M-26DEC121100",
            "maturity_ts_ms": 1797091200000,
            "candlesticks": {"1M": [{"open_ts_ms": 1797091080000, "open": 1.0, "high": 2.0, "low": 0.5, "close": 1.5}]},
            "timeseries": [
                {"t": 1797087526000, "v": 48045.287000000004},
                {"t": 1797087527000, "v": 48044.459},
                {"t": 1797087528000, "v": "bad"},
                {"t": 1797087529000},
            ],
        },
        "is_historical": False,
        "default_range": "1H",
        "range_options": ["1H"],
    }
}


def test_parse_live_data_real_shape():
    ld = parse_live_data(LIVE_DATA)
    assert ld.event_ticker == "KXBTC15M-26DEC121100"
    assert ld.maturity_ts == 1797091200.0
    assert ld.points == [(1797087526, 48045.287000000004), (1797087527, 48044.459)]
    with pytest.raises(ValueError):
        parse_live_data({"nope": 1})


def cfb_msg(value="68000.12", time_ms=1710000000123, **over) -> dict:
    msg = {
        "index_id": "BRTI",
        "received_at": 1710000000200,
        "data": json.dumps({"type": "value", "id": "BRTI", "time": time_ms, "value": value}),
        "avg_60s_data": {"value": "68000.12000000", "window_size": 3, "window_start_ts_ms": 1709999940123, "window_end_ts_exclusive": 1710000000123},
    }
    msg.update(over)
    return {"type": "cfbenchmarks_value", "sid": 1, "seq": 42, "sending_ts_ms": 1710000000300, "msg": msg}


def test_parse_cfbenchmarks_value_doc_sample():
    p = parse_cfb_message(cfb_msg())
    assert p is not None
    assert p.index_id == "BRTI" and p.value == 68000.12
    assert p.ts == pytest.approx(1710000000.123)
    assert p.received_at == pytest.approx(1710000000.2)
    assert p.avg_60s == pytest.approx(68000.12)
    assert p.window15 is None


def test_parse_cfbenchmarks_value_window15_and_rejects():
    w = {"value": "68000.23000000", "window_size": 14, "window_start_ts_ms": 1709999980000, "window_end_ts_exclusive": 1710000000123}
    p = parse_cfb_message(cfb_msg(last_60s_windowed_average_15min=w))
    assert p is not None and p.window15 == {
        "value": 68000.23, "window_size": 14, "window_start_ts_ms": 1709999980000.0, "window_end_ts_exclusive": 1710000000123.0,
    }
    assert parse_cfb_message(cfb_msg(index_id="ETHUSD_RTI")) is None  # other index
    assert parse_cfb_message(cfb_msg(data="not json")) is None
    assert parse_cfb_message(cfb_msg(value="abc")) is None
    assert parse_cfb_message(cfb_msg(value="-5")) is None
    assert parse_cfb_message({"type": "cfbenchmarks_value", "msg": None}) is None
    # frame time missing -> falls back to received_at
    m = cfb_msg()
    m["msg"]["data"] = json.dumps({"type": "value", "id": "BRTI", "value": "1.5"})
    assert parse_cfb_message(m).ts == pytest.approx(1710000000.2)


def test_ws_feed_handles_cfbenchmarks_value(tmp):
    from backend.ingestion.kalshi_ws import KalshiWsFeed

    hub = MarketDataHub(make_settings(tmp), clock=SimClock(1710000001.0))
    feed = KalshiWsFeed(hub)
    cmd = feed.cfb_subscribe_command()
    assert cmd["cmd"] == "subscribe"
    assert cmd["params"] == {"channels": ["cfbenchmarks_value"], "index_ids": ["BRTI"]}
    assert feed.handle_message(cfb_msg(), 1710000000.5) is None
    assert hub.latest_spot() == (pytest.approx(1710000000.123), 68000.12)
    assert hub.spot_by_sec[1710000000] == 68000.12
    assert hub.health["brti"].connected and not hub.health["brti"].stale
    # unsubscribing from a market must not drop the BRTI subscription
    feed.sids.update({"orderbook_delta": 5, "cfbenchmarks_value": 9})
    assert feed.unsubscribe_command()["params"]["sids"] == [5]
    # seq gap is counted
    feed.handle_message(cfb_msg(time_ms=1710000001123) | {"seq": 50}, 1710000001.5)
    assert hub.health["brti"].gaps == 1


# --------------------------------------------------------------------------- rolling average math
def test_rolling_average_matches_strike_and_settlement_definitions():
    open_ts, close_ts = BASE, BASE + 900
    path = brti_path(open_ts - 200, close_ts + 5)
    avg = rolling_avg(path, open_ts - 100, close_ts + 5)
    strike = sum(path[s] for s in range(open_ts - 60, open_ts)) / 60.0
    settle = sum(path[s] for s in range(close_ts - 60, close_ts)) / 60.0
    assert avg[open_ts - 1] == pytest.approx(strike)  # floor_strike == avg60 at open-1 s
    assert avg[close_ts - 1] == pytest.approx(settle)  # expiration_value == avg60 at close-1 s
    # the value a second later differs (it is a different window)
    assert avg[close_ts] != pytest.approx(settle)


# --------------------------------------------------------------------------- settlement window from raw prints
def test_window_observed_matches_raw_prints_exactly():
    close = BASE + 900
    path = brti_path(close - 400, close + 5, 11)
    pm = replace(mk_market(BASE, 48_000.0), close_ts=float(close - 1))  # pricing market: last averaged sample = close-1
    F = close - 60
    now = close - 30 + 0.4
    obs = window_observed(pm, now, path)
    assert obs.n_official == obs.n_expected == int(now) - F + 1 and obs.coverage == 1.0
    assert obs.values == [path[s] for s in range(F, int(now) + 1)]  # the very raw prints, no estimate, no shift
    assert obs.avg_so_far == pytest.approx(sum(obs.values) / len(obs.values))
    assert obs.last_official_sec == int(now)


def test_settlement_value_is_the_average_of_the_60_raw_prints_and_matches_avg60():
    close = BASE + 900
    path = brti_path(close - 400, close + 5, 11)
    avg = rolling_avg(path, close - 340, close + 5)
    m = mk_market(BASE, 48_000.0)
    settle = sum(path[s] for s in range(close - 60, close)) / 60.0
    assert settlement_from_prints(m, path, 1.0) == pytest.approx(settle, abs=1e-9)
    assert avg[close - 1] == pytest.approx(settle)  # Kalshi's published value agrees (cross-check only)
    pm = replace(m, close_ts=float(close - 1))
    obs = window_observed(pm, close + 3.0, path)
    assert len(obs.values) == 60 and obs.n_official == 60
    assert sum(obs.values) / 60.0 == pytest.approx(settle, abs=1e-9)


def test_window_with_missing_prints_reports_low_coverage():
    close = BASE + 900
    path = brti_path(close - 400, close + 5, 12)
    pm = replace(mk_market(BASE, 48_000.0), close_ts=float(close - 1))
    holes = {s: v for s, v in path.items() if not (close - 50 <= s < close - 40)}
    obs = window_observed(pm, close - 20.0, holes)
    assert obs.n_official == obs.n_expected - 10 and obs.coverage < 1.0
    assert len(obs.values) == obs.n_expected  # the holes are forward-filled for the model, not counted as official


# --------------------------------------------------------------------------- hub: sources, staleness, replay
def test_hub_dedupes_backfills_and_orders(tmp):
    clock = SimClock(2000.0)
    hub = MarketDataHub(make_settings(tmp), clock=clock)
    assert hub.brti_source(2000.0) == "none"
    assert hub.on_brti_avg60([(1990, 10.0), (1991, 11.0), (1991, 11.0)], 2000.0) == 2
    assert hub.on_brti_avg60([(1991, 99.0), (1992, 12.0)], 2000.5) == 1  # existing second is not overwritten
    assert hub.avg60_by_sec[1991] == 11.0
    assert hub.on_brti_avg60([(1980, 5.0)], 2001.0) == 1  # older backfill arrives later
    assert [t for t, _ in hub.brti_avg60] == [1980, 1990, 1991, 1992]
    assert hub.latest_avg60() == (1992, 12.0)
    assert hub.brti_source(2001.0) == "kalshi_live_data_avg60"
    assert hub.brti_source(2001.0 + hub.settings.kalshi.brti_stale_after_s + 1) == "none"


def test_only_the_fresh_raw_print_counts_as_the_price(tmp):
    clock = SimClock(5000.0)
    hub = MarketDataHub(make_settings(tmp), clock=clock)
    hub.on_brti_avg60([(4998, 100.0)], 5000.0)
    assert hub.brti_source(5000.0) == "kalshi_live_data_avg60"
    assert hub.official_spot(5000.0) is None  # avg60 alone is never a price
    ok, reasons = hub.data_ok(5000.0)
    assert not ok and reasons[0] == "Official BRTI price unavailable"
    hub.on_brti_spot(4999.0, 101.0, 5000.0)
    assert hub.brti_source(5000.0) == "kalshi_ws_raw" and hub.official_spot(5000.0) == (4999.0, 101.0)
    assert "Official BRTI price unavailable" not in hub.data_ok(5000.0)[1]
    # the WS drops, REST keeps going: back to avg60-only = no price
    hub.on_brti_avg60([(5006, 102.0)], 5008.0)
    assert hub.brti_source(5008.0) == "kalshi_live_data_avg60" and hub.official_spot(5008.0) is None
    assert hub.brti_source(5008.0 + 10) == "none"
    # avg60 polling does not keep the official-price feed health alive
    assert hub.health["brti"].last_msg_ts == 5000.0


def test_brti_candles_from_one_second_prints(tmp):
    clock = SimClock(1_800_000_000.0)
    hub = MarketDataHub(make_settings(tmp), clock=clock)
    t0 = 1_800_000_000  # multiple of 15, 60 and 300
    vals = [100.0 + ((i * 7) % 11) - 5 for i in range(125)]
    for i, v in enumerate(vals):
        hub.on_brti_spot(t0 + i + 0.35, v, recv_ts=t0 + i + 0.4)
    hub.brti_candles.on_time(t0 + 125.0)
    c1 = hub.brti_candles.get(1, None, include_forming=False)
    assert len(c1) == 125
    assert all(c.open == c.high == c.low == c.close for c in c1)  # a 1 s candle is a single print
    assert [c.close for c in c1] == vals and all(c.volume == 0 for c in c1)
    c60 = hub.brti_candles.get(60, None, include_forming=False)
    assert len(c60) == 2
    assert (c60[0].open, c60[0].high, c60[0].low, c60[0].close) == (vals[0], max(vals[:60]), min(vals[:60]), vals[59])
    assert (c60[1].open, c60[1].close) == (vals[60], vals[119])
    c5 = hub.brti_candles.get(5, None, include_forming=False)
    assert c5[0].high == max(vals[:5]) and c5[0].low == min(vals[:5]) and c5[0].close == vals[4]
    c15 = hub.brti_candles.get(15, None, include_forming=False)
    assert c15[1].open == vals[15] and c15[1].close == vals[29]
    assert hub.brti_candles.get(300, None, include_forming=True)[0].open == vals[0]


def test_brti_candles_leave_gaps_instead_of_filling(tmp):
    clock = SimClock(1_800_000_000.0)
    hub = MarketDataHub(make_settings(tmp), clock=clock)
    t0 = 1_800_000_000
    for i in list(range(0, 10)) + list(range(40, 50)):  # 30 s without prints
        hub.on_brti_spot(t0 + i + 0.2, 100.0 + i, recv_ts=t0 + i + 0.3)
    hub.brti_candles.on_time(t0 + 60.0)
    starts = [c.start for c in hub.brti_candles.get(1, None, include_forming=False)]
    assert starts == [t0 + i for i in list(range(0, 10)) + list(range(40, 50))]
    five = [c.start for c in hub.brti_candles.get(5, None, include_forming=False)]
    assert t0 + 15 not in five and t0 + 30 not in five  # no invented bars


def test_backfill_from_recorded_official_prints_only(tmp):
    import os

    from backend.api.engine import Engine
    from backend.storage.parquet_recorder import RawEventRecorder

    root = os.path.join(tmp, "raw")
    rec = RawEventRecorder(root, background=False)
    t0 = 1_800_000_000 - 3000
    for i in range(0, 600):
        if 200 <= i < 260:
            continue  # a recorded outage stays a gap
        rec.record("brti_spot", t0 + i + 0.4, {"ts": t0 + i + 0.4, "t": float(t0 + i), "value": 50_000.0 + i})
    rec.record("brti_spot", t0 + 700.4, {"ts": t0 + 700.4, "t": float(t0 + 700), "value": 1.0, "mock": True})  # synthetic: ignored
    rec.record("brti_avg60", t0 + 5.0, {"ts": t0 + 5.0, "points": [[t0 + 1, 12345.0]]})  # cross-check data: ignored
    rec.close()
    eng = Engine(make_settings(tmp), clock=SimClock(t0 + 800.0))
    n = eng.backfill_official_history(root, t0 + 800.0)
    assert n == 540
    c1 = eng.hub.brti_candles.get(1, None, include_forming=True)
    assert len(c1) == 540 and c1[0].close == 50_000.0 and c1[-1].close == 50_599.0
    assert eng.hub.spot_by_sec[t0 + 10] == 50_010.0 and (t0 + 230) not in eng.hub.spot_by_sec
    assert eng.hub.brti_candles.get(60, None, include_forming=True)[0].start == (t0 // 60) * 60
    assert not eng.hub.avg60_by_sec  # avg60 is never backfilled into anything the analysis reads
    out = eng.candles(1, 1000, "brti")
    assert [c["close"] for c in out["candles"]] == [c.close for c in c1]
    assert "history_shifted_until" not in out["meta"] and out["meta"]["backfilled_from"] == t0 + 0.0
    assert not eng.hub.brti_spot_fresh(t0 + 800.0)  # history never makes a dead feed look alive
    eng.prime_from_candles()
    assert eng.vol.n_returns > 0  # volatility warmed from the official prints


def test_replay_of_brti_events(tmp):
    clock = SimClock(100.0)
    rec = []
    a = MarketDataHub(make_settings(tmp), clock=clock)
    a.add_event_listener(lambda k, p: rec.append((k, dict(p))))
    a.on_brti_avg60([(90, 50.0), (91, 51.0)], 100.0)
    a.on_brti_spot(100.2, 52.0, 100.3)
    a.on_settlement_result("T-1", 51.5, "yes")
    kinds = [k for k, _ in rec]
    assert kinds == ["brti_avg60", "brti_spot", "kalshi_settlement"]
    b = MarketDataHub(make_settings(tmp), clock=SimClock(0.0))
    for k, p in json.loads(json.dumps(rec)):  # through JSON like the parquet recorder
        b.apply_raw_event(k, p)
    assert b.avg60_by_sec == a.avg60_by_sec and list(b.brti_spot) == list(a.brti_spot)
    assert b.settlements == {"T-1": {"expiration_value": 51.5, "result": "yes"}}
    assert b.brti_source(100.5) == "kalshi_ws_raw"


# --------------------------------------------------------------------------- REST feed (fake client)
class FakeClient:
    def __init__(self, hub, resp):
        self.hub, self.resp, self.calls = hub, resp, []

    async def get_live_data(self, event_ticker):
        self.calls.append(event_ticker)
        return self.resp


def test_rest_feed_backfills_then_polls_incrementally(tmp):
    clock = SimClock(1797087530.0)
    hub = MarketDataHub(make_settings(tmp), clock=clock)
    hub.set_market(replace(mk_market(1797087000, 48000.0), event_ticker="KXBTC15M-26DEC121100"), 1797087530.0)
    feed = BrtiRestFeed(hub, FakeClient(hub, LIVE_DATA))
    n = asyncio.run(feed.poll_once())
    assert n == 2 and feed.client.calls == ["KXBTC15M-26DEC121100"]
    assert hub.avg60_by_sec[1797087527] == 48044.459
    # next poll carries one more second; only that second is new
    resp = json.loads(json.dumps(LIVE_DATA))
    resp["live_data"]["details"]["timeseries"] = [{"t": 1797087527000, "v": 48044.459}, {"t": 1797087528000, "v": 48046.0}]
    feed.client.resp = resp
    assert asyncio.run(feed.poll_once()) == 1
    assert hub.latest_avg60() == (1797087528, 48046.0)
    assert feed.backoff_delay() >= hub.settings.kalshi.brti_poll_s
    feed.failures = 3
    assert feed.backoff_delay() == pytest.approx(min(hub.settings.kalshi.brti_backoff_max_s, hub.settings.kalshi.brti_poll_s * 8))
    feed.failures = 50
    assert feed.backoff_delay() == hub.settings.kalshi.brti_backoff_max_s


# --------------------------------------------------------------------------- mock BRTI consistency
def test_mock_brti_strike_and_settlement_consistency(tmp):
    from backend.ingestion.mock_feeds import MockBtcFeed, MockKalshiFeed

    s = make_settings(tmp)
    hub = MarketDataHub(s)
    btc = MockBtcFeed(hub, seed=5, prefill_s=1500)
    brti = MockBrtiFeed(hub, btc)
    hub.brti_mock = brti
    btc.prefill()
    brti.prefill()
    assert hub.brti_avg60  # backfilled history
    kal = MockKalshiFeed(hub, btc, seed=1)
    import time

    now = time.time()
    mkt = kal._make_market(now)
    open_ts = int(mkt.open_ts)
    if mkt.strike is not None and "started mid-window" not in kal.note:
        assert mkt.strike == pytest.approx(round(brti.avg60_at(open_ts - 1), 2), abs=0.006)
    # the published avg60 history is the same rolling average as the mock BRTI definition
    t, v = hub.latest_avg60()
    assert v == pytest.approx(sum(brti.value_at(x) for x in range(t - 59, t + 1)) / 60.0)
    # settlement value of a window that is fully inside the model history == avg60 at close-1
    close = t + 1
    assert brti.settlement_value(close) == pytest.approx(round(hub.avg60_by_sec[close - 1], 2), abs=0.006)
    assert "MOCK" in hub.health["brti"].detail


# --------------------------------------------------------------------------- engine integration
def test_engine_ignores_avg60_for_prices_and_never_calibrates_a_basis(tmp):
    eng, hub, clock, mkt, px = build_engine(tmp)
    now = clock.now()
    hub.on_brti_avg60([(int(now) - 2, px + OFFSET + 500.0)], now)  # absurd cross-check value: must change nothing
    ctx = eng.tick(now, raise_errors=True)
    st = eng.state()["btc"]
    assert st["basis"] == 0.0 and st["basis_known"] and st["basis_source"] == "none"
    assert st["price_source"] == "brti_official" and st["price"] == pytest.approx(px + OFFSET, abs=0.01)
    assert st["brti_avg60"] == px + OFFSET + 500.0  # shown as a cross-check
    assert ctx.fv is not None and ctx.fv.ref_price == pytest.approx(px + OFFSET, abs=0.01) and ctx.fv.basis == 0.0
    assert eng._pricing_settings(now).pricing.basis_known_sd == eng.settings.pricing.official_extra_sd == 0.0
    for d in ("UP", "DOWN"):
        pj = eng.state()["projections"][d]
        assert pj is not None and pj["basis"] == 0.0


def test_official_raw_goes_away_then_everything_stops(tmp):
    eng, hub, clock, mkt, px = build_engine(tmp)
    now = clock.now()
    eng.tick(now, raise_errors=True)
    assert eng.state()["signals_enabled"]
    later = now + 8.0
    clock.set(later)
    refresh_feeds(hub, later, px)  # also pushes a fresh print
    assert eng.tick(later, raise_errors=True).data_ok
    # the raw feed dies (Coinbase / Kalshi are fine): after >3 s signals are off, with an explicit reason
    t = later + 4.0
    clock.set(t)
    hub.on_btc_book(__import__("tests.engine_helpers", fromlist=["mk_btc_book"]).mk_btc_book(t, px), recv_ts=t)
    hub.on_btc_trade(__import__("backend.core.models", fromlist=["Trade"]).Trade(t, px, 0.01, "buy", "z"), recv_ts=t)
    hub.touch_market(t)
    from tests.engine_helpers import mk_kbook

    hub.on_kalshi_book(mk_kbook(mkt.ticker, t), recv_ts=t)
    ctx = eng.tick(t, raise_errors=True)
    assert not ctx.data_ok and "Official BRTI price unavailable" in ctx.reasons and ctx.fv is None
    assert eng.state()["btc"]["price"] is None


def test_engine_official_settlement_order(tmp):
    eng, hub, clock, mkt, px = build_engine(tmp, now_off=880.0)
    close = int(mkt.close_ts)
    assert eng.official_settlement(mkt) is None
    # the raw prints of the final window decide the settlement value
    for s in range(int(clock.now()) + 1, close):
        hub.on_brti_spot(float(s), 99_900.0 + 0.25 * (s - (close - 60)), recv_ts=float(s))
    mean = sum(hub.spot_by_sec[s] for s in range(close - 60, close)) / 60.0
    assert eng.official_settlement(mkt) == (round2(mean), "official raw prints")
    # Kalshi's number wins once known
    hub.on_settlement_result(mkt.ticker, 48029.5, "yes")
    assert eng.official_settlement(mkt) == (48029.5, "expiration_value")
    clock.set(close + 3.0)
    refresh_feeds(hub, close + 3.0, px)
    eng.tick(close + 3.0, raise_errors=True)
    ls = eng.state()["last_settlement"]
    assert ls["ticker"] == mkt.ticker and ls["official"] and ls["value"] == 48029.5 and ls["result_kalshi"] == "yes"


def test_avg60_is_only_a_last_resort_for_the_settlement_number(tmp):
    eng, hub, clock, mkt, px = build_engine(tmp, now_off=880.0)
    close = int(mkt.close_ts)
    hub.on_brti_avg60([(close - 1, 48123.4567)], close + 2.0)
    assert eng.official_settlement(mkt) == (48123.46, "official avg60")  # no raw prints in the window: verification value only


def test_window_gap_disables_signals(tmp):
    eng, hub, clock, mkt, px = build_engine(tmp, now_off=870.0)  # inside the settlement window (close - 30 s)
    for s in range(int(BASE) + 841, int(BASE) + 870):
        hub.spot_by_sec.pop(s, None)  # most of the window has no official print
    now = clock.now()
    refresh_feeds(hub, now, px)
    ctx = eng.tick(now, raise_errors=True)
    assert not ctx.data_ok and any("official BRTI prints seen" in r for r in ctx.reasons)


def test_paper_reconcile_corrects_and_confirms(tmp):
    from backend.core.models import PaperTrade
    from backend.paper_trading.simulator import PaperTrader, _Ctx

    pt = PaperTrader(make_settings(tmp))
    wrong = PaperTrade(id="a", signal_id="s1", ticker="T", direction="UP", setup_type="combined", opportunity_score=80, qty=10,
                       status="closed", entry_price=0.4, entry_fee=0.1, exit_price=1.0, exit_reason="expiry_settlement", pnl=5.9)
    right = PaperTrade(id="b", signal_id="s2", ticker="T", direction="DOWN", setup_type="combined", opportunity_score=80, qty=10,
                       status="closed", entry_price=0.4, entry_fee=0.1, exit_price=1.0, exit_reason="expiry_settlement", pnl=5.9)
    for t in (wrong, right):
        pt.trades[t.id] = t
        pt._ctx[t.id] = _Ctx(entry_due=0, ref_ask=0.4, created=0, exit_filled=10)
    assert pt.reconcile("T", "no", 47000.0) == 1  # official result NO: the UP trade lost, the DOWN trade won
    assert wrong.exit_price == 0.0 and wrong.pnl == pytest.approx(-0.4 * 10 - 0.1) and "RECONCILED" in wrong.note
    assert right.exit_price == 1.0 and "confirmed" in right.note
    assert pt.reconcile("T", "no") == 0  # idempotent


def test_event_ticker_shift_and_rounding():
    from backend.ingestion.brti_feed import round2, shift_event_ticker

    assert shift_event_ticker("KXBTC15M-26DEC121145", 15) == "KXBTC15M-26DEC121200"
    assert shift_event_ticker("KXBTC15M-26DEC122345", 30) == "KXBTC15M-26DEC130015"
    assert shift_event_ticker("garbage", 15) is None
    assert round2(48187.374999999956) == 48187.38  # live-verified: float noise must not flip the half-up cent
    assert round2(2.344) == 2.34


def test_rest_feed_polls_next_event_after_close(tmp):
    clock = SimClock(1797092100.0 - 5)
    hub = MarketDataHub(make_settings(tmp), clock=clock)
    m = replace(mk_market(1797091200, 48000.0), event_ticker="KXBTC15M-26DEC121115")
    hub.set_market(m, clock.now())
    feed = BrtiRestFeed(hub, FakeClient(hub, LIVE_DATA))
    assert feed.event_ticker() == "KXBTC15M-26DEC121115"
    clock.set(1797092100.0 + 3)  # closed, next market not discovered yet: keep the official average flowing
    assert feed.event_ticker() == "KXBTC15M-26DEC121130"
    clock.set(1797092100.0 + 903)
    assert feed.event_ticker() == "KXBTC15M-26DEC121145"
