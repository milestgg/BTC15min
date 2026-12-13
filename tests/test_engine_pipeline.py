import pytest

from backend.core.models import Signal
from tests.engine_helpers import BASE, OFFSET, build_engine, make_tmpdir, mk_market, refresh_feeds, rm

STATE_KEYS = {
    "ts", "mode", "btc", "market", "health", "signals_enabled", "disabled_reasons", "regime", "volatility",
    "indicators", "analysis", "fair_value", "contracts", "projections", "scenario_grid", "no_trade",
    "active_signals", "recent_exit_alerts", "paper",
}


@pytest.fixture
def tmp():
    d = make_tmpdir()
    yield d
    rm(d)


def test_tick_produces_fair_value_and_evaluations(tmp):
    eng, hub, clock, mkt, px = build_engine(tmp, strike_delta=25.0)
    now = clock.now()
    ctx = eng.tick(now, raise_errors=True)
    assert ctx is not None and ctx.data_ok, ctx.reasons
    assert ctx.fv is not None and 0.0 < ctx.fv.p_up < 1.0
    assert ctx.fv.tau_s == pytest.approx(mkt.close_ts - now)
    assert set(ctx.scan.evaluations) == {"UP", "DOWN"}
    assert ctx.analysis is not None and ctx.analysis.bullish is not None
    assert ctx.grid is not None and len(ctx.grid["prices"]) >= 19
    # grid prices are in BRTI terms: the official strike is one of the rows
    assert round(mkt.strike, 2) in ctx.grid["prices"]
    st = eng.state()
    assert STATE_KEYS <= set(st)
    assert st["btc"]["strike_proxy"] == mkt.strike  # no proxy space: the strike is the official strike
    assert st["btc"]["basis"] == 0.0
    assert st["market"]["strike"] == mkt.strike and st["market"]["tau_s"] > 0
    assert st["contracts"]["UP"]["quote"]["ask"] is not None
    assert st["volatility"]["sigma_per_sec"] is not None
    assert st["signals_enabled"] is True


def test_decisions_run_on_the_official_print_not_coinbase(tmp):
    eng, hub, clock, mkt, px = build_engine(tmp, strike_delta=40.0)
    ctx = eng.tick(clock.now(), raise_errors=True)
    st = eng.state()
    official = hub.latest_spot()[1]
    assert official == pytest.approx(px + OFFSET, abs=0.01)  # the official print differs from Coinbase by OFFSET
    assert st["btc"]["price"] == official and st["btc"]["price_source"] == "brti_official" and st["btc"]["official_available"]
    assert st["btc"]["brti_source"] == "kalshi_ws_raw"
    assert st["btc"]["coinbase_price"] == pytest.approx(px, abs=1.0)
    assert st["btc"]["basis"] == 0.0 and st["btc"]["ref_price"] == official
    # fair value, analysis price and the grid are all in official terms
    assert ctx.fv.ref_price == official and ctx.analysis.price == official
    assert min(abs(p - official) for p in ctx.grid["prices"]) < 1.0
    # the BRTI candles end at the official print, the Coinbase candles at the Coinbase price
    b = hub.brti_candles.get(1, 3, include_forming=True)[-1]
    assert b.close == official
    assert hub.candles.get(1, 3, include_forming=True)[-1].close == pytest.approx(px, abs=5.0)


def test_signals_disabled_without_fresh_official_price(tmp):
    eng, hub, clock, mkt, px = build_engine(tmp)
    now = clock.now()
    assert eng.tick(now, raise_errors=True).data_ok
    # Coinbase / Kalshi stay perfectly fresh, only the official print stops
    t = now + 3.5
    clock.set(t)
    hub.on_btc_trade(__import__("backend.core.models", fromlist=["Trade"]).Trade(t, px, 0.01, "buy", "x"), recv_ts=t)
    from tests.engine_helpers import mk_btc_book, mk_kbook

    hub.on_btc_book(mk_btc_book(t, px), recv_ts=t)
    hub.touch_market(t)
    hub.on_kalshi_book(mk_kbook(mkt.ticker, t), recv_ts=t)
    # the avg60 cross-check feed is alive: it must NOT be accepted as a price
    hub.on_brti_avg60([(int(t) - 2, px + OFFSET)], t)
    ctx = eng.tick(t, raise_errors=True)
    assert not ctx.data_ok and "Official BRTI price unavailable" in ctx.reasons
    assert ctx.fv is None and ctx.brti is None and ctx.scan.new_signals == []
    st = eng.state()
    assert st["signals_enabled"] is False and "Official BRTI price unavailable" in st["disabled_reasons"]
    assert st["btc"]["price"] is None and st["btc"]["official_available"] is False and st["btc"]["price_source"] == "unavailable"
    assert st["btc"]["brti_source"] == "kalshi_live_data_avg60"
    from backend.api.engine import NotReady

    with pytest.raises(NotReady):
        eng.scenario(px, 10)
    # 2.9 s old is still fresh, 3.1 s is not (kalshi.official_spot_max_age_s = 3)
    hub.on_brti_spot(float(int(t)), px + OFFSET, recv_ts=t)
    assert hub.official_spot(t + 2.9) is not None and hub.official_spot(t + 3.1) is None


def test_stale_data_disables_signals(tmp):
    eng, hub, clock, mkt, px = build_engine(tmp)
    eng.tick(clock.now(), raise_errors=True)
    assert eng.state()["signals_enabled"] is True
    later = clock.now() + 60.0  # no feed messages for a minute
    clock.set(later)
    ctx = eng.tick(later, raise_errors=True)
    assert ctx.data_ok is False
    st = eng.state()
    assert st["signals_enabled"] is False
    assert any("stale" in r for r in st["disabled_reasons"])
    assert ctx.scan.new_signals == []
    assert any("data not OK" in r for r in st["no_trade"]["reasons"])


def test_volatility_warmup_disables_signals(tmp):
    eng, hub, clock, mkt, px = build_engine(tmp)
    eng.vol.reset()
    ctx = eng.tick(clock.now(), raise_errors=True)
    assert ctx.fv is None and not ctx.data_ok
    assert any("warming" in r for r in eng.state()["disabled_reasons"])


def test_market_change_expires_signals_and_settles_from_raw_prints(tmp):
    eng, hub, clock, mkt, px = build_engine(tmp)
    eng.tick(clock.now(), raise_errors=True)
    sig = Signal(
        id="x1", ts=clock.now(), ticker=mkt.ticker, direction="UP", setup_type="combined", btc_price=px, strike=mkt.strike,
        tau_s=300, entry_ask=0.5, fair_value=0.6, undervaluation=0.1, bull_score=80, bear_score=10, reversal_score=80,
        opportunity_score=80, btc_target=None, btc_invalidation=None, projected_exit_bid=None, invalidation_bid=None,
        net_profit_est=0.1, downside_est=0.05, risk_reward=2.0, max_hold_s=120,
    )
    eng.scanner._active[sig.id] = sig
    for sec in range(BASE + 601, BASE + 901):  # official prints up to the old market's close
        hub.on_brti_spot(float(sec), round(px + OFFSET + 10.0, 2), recv_ts=float(sec))
    now = BASE + 900.0 + 1.0
    clock.set(now)
    refresh_feeds(hub, now, px)
    nxt = mk_market(BASE + 900.0, round(px + OFFSET + 5.0, 2))
    hub.set_market(nxt, now)  # fires the listener
    assert sig.status == "expired" and not eng.scanner.active_signals()
    assert eng._calibrated == (nxt.ticker, nxt.strike)
    # settlement of the closed market = average of the 60 official raw prints before close (never Coinbase, never a basis)
    assert eng._settle_est[mkt.ticker] == pytest.approx(round(px + OFFSET + 10.0, 2), abs=0.006)
    assert eng._settle_src[mkt.ticker] == "official raw prints"
    ctx = eng.tick(now, raise_errors=True)
    assert ctx.market.ticker == nxt.ticker


def test_scenario_is_in_official_brti_terms(tmp):
    eng, hub, clock, mkt, px = build_engine(tmp, strike_delta=10.0)
    eng.tick(clock.now(), raise_errors=True)
    o = px + OFFSET
    up_lo = eng.scenario(o - 100, 30)
    up_hi = eng.scenario(o + 100, 30)
    assert up_hi["basis"] == 0.0
    assert up_hi["up_value"] > up_lo["up_value"]
    assert up_hi["up_value"] + up_hi["down_value"] == pytest.approx(1.0)
    # at the strike (proxy space) with ~no time left the value is near 0.5; far above -> near 1
    assert eng.scenario(o + 5000, 60)["up_value"] > 0.99


def test_candles_overlays_shape(tmp):
    eng, hub, clock, mkt, px = build_engine(tmp)
    r = eng.candles(60, 100)
    assert r["tf"] == 60 and 0 < len(r["candles"]) <= 100
    assert {"start", "open", "high", "low", "close", "volume", "closed"} <= set(r["candles"][0])
    assert set(r["overlays"]) == {"vwap", "ema9", "ema21"}
    assert r["overlays"]["ema9"] and set(r["overlays"]["ema9"][0]) == {"time", "value"}
    with pytest.raises(ValueError):
        eng.candles(7, 10)
