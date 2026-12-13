"""The price every decision runs on is the official raw BRTI print: replay fidelity, exits, candles endpoint, mock-mode paths."""

from __future__ import annotations

import dataclasses
import math
import random
from pathlib import Path

import pytest
import yaml

from backend.api.engine import DEFAULT_SQLITE, Engine, sqlite_path_for
from backend.core.clock import SimClock
from backend.core.config import ROOT_DIR, Settings, load_settings
from backend.core.models import Signal
from backend.ingestion.hub import MarketDataHub
from backend.opportunity_scanner.exits import check_exits
from backend.pricing.execution import contract_quote
from tests.engine_helpers import BASE, OFFSET, build_engine, make_settings, make_tmpdir, mk_btc_book, mk_kbook, mk_market, refresh_feeds, rm


@pytest.fixture()
def tmp():
    d = make_tmpdir()
    yield d
    rm(d)


# --------------------------------------------------------------------------- replay uses the recorded official prints
def _recorded_session(t0: float, seconds: int, seed: int = 4):
    """Chronological raw events like data/raw: Coinbase trades/books, Kalshi market/book and OFFICIAL brti_spot prints (Coinbase - 23)."""
    rng = random.Random(seed)
    ev = []
    px = 100_000.0
    mkt = mk_market(BASE, 99_980.0)
    from dataclasses import asdict

    ev.append((t0, "kalshi_market", {"ts": t0, **asdict(mkt)}))
    for i in range(seconds):
        t = t0 + i
        px += rng.gauss(0, 3.0)
        ev.append((t + 0.1, "btc_trade", {"ts": t + 0.1, "price": round(px, 2), "size": 0.05, "side": "buy" if i % 2 else "sell", "trade_id": f"x{i}"}))
        ev.append((t + 0.2, "btc_book", {"ts": t + 0.2, "bids": [[math.floor(px) - j, 1.0] for j in range(30)],
                                          "asks": [[math.floor(px) + 1 + j, 1.0] for j in range(30)], "sequence": i, "valid": True}))
        ev.append((t + 0.3, "kalshi_book", {"ts": t + 0.3, "ticker": mkt.ticker, "yes_bids": [[0.48, 200.0], [0.47, 200.0]],
                                             "no_bids": [[0.48, 200.0], [0.47, 200.0]], "seq": i, "valid": True}))
        ev.append((t + 0.4, "brti_spot", {"ts": t + 0.4, "t": float(t), "value": round(px + OFFSET, 2)}))
    ev.sort(key=lambda e: e[0])
    return ev, mkt


def _replay(tmp, events, mode="live"):
    s = make_settings(tmp, app={"data_mode": mode})
    clock = SimClock(0.0)
    hub = MarketDataHub(s, clock=clock)
    eng = Engine(s, clock=clock, hub=hub, build_state=False, publish=False)
    ctxs = []
    nxt = events[0][0]
    for ts, kind, payload in events:
        while nxt <= ts:
            clock.set(nxt)
            c = eng.tick(nxt, raise_errors=True)
            ctxs.append((nxt, c, hub.latest_spot()))
            nxt += 0.5
        clock.set(ts)
        hub.apply_raw_event(kind, payload)
    return eng, hub, ctxs


def test_replay_prices_everything_off_the_recorded_official_prints(tmp):
    t0 = BASE + 100.0
    events, mkt = _recorded_session(t0, 200)
    printed = {p["t"]: p["value"] for _, k, p in events if k == "brti_spot"}
    eng, hub, ctxs = _replay(tmp, events)
    seen = 0
    for now, c, sp in ctxs:
        if c is None or c.analysis is None or c.brti is None:
            continue
        # the analyzer's price IS the newest recorded official print at that simulated time, to the cent
        assert c.analysis.price == printed[sp[0]] and c.brti == printed[sp[0]]
        seen += 1
    assert seen > 100
    # the BRTI candles are exactly the recorded prints; the Coinbase candles differ by the (large) offset
    c1 = hub.brti_candles.get(1, None, include_forming=True)
    assert [c.close for c in c1][:50] == [printed[float(c.start)] for c in c1][:50]
    cb = hub.candles.get(1, None, include_forming=True)
    assert abs(cb[10].close - hub.brti_candles.get(1, None, True)[10].close - (-OFFSET)) < 30 and cb[10].close != c1[10].close


def test_live_replay_ignores_synthetic_prints_and_a_missing_feed_disables_signals(tmp):
    t0 = BASE + 100.0
    events, _ = _recorded_session(t0, 60)
    mockified = [(ts, k, {**p, "mock": True} if k == "brti_spot" else p) for ts, k, p in events]
    eng, hub, ctxs = _replay(tmp, mockified, mode="live")
    assert not hub.brti_spot  # synthetic prints are never official
    assert all(c is None or not c.data_ok for _, c, _ in ctxs)
    assert any("Official BRTI price unavailable" in (c.reasons or []) for _, c, _ in ctxs if c is not None)
    # a hole in the recording: signals go off after 3 s and come back with the prints
    holed = [e for e in events if not (t0 + 30 <= e[0] < t0 + 40) or e[1] != "brti_spot"]
    eng2, hub2, ctxs2 = _replay(tmp, holed)
    off = [now - t0 for now, c, _ in ctxs2 if c is not None and now - t0 > 5 and "Official BRTI price unavailable" in (c.reasons or [])]
    assert off and min(off) >= 30 + 3 - 1 and max(off) <= 40.5


# --------------------------------------------------------------------------- exits compare against the official spot
def test_invalidation_checked_against_the_live_official_print_not_coinbase(tmp):
    eng, hub, clock, mkt, px = build_engine(tmp)
    now = clock.now()
    ctx = eng.tick(now, raise_errors=True)
    official = ctx.brti
    assert official == pytest.approx(px + OFFSET, abs=0.01) and ctx.analysis.price == official
    sig = Signal(
        id="e1", ts=now - 5, ticker=mkt.ticker, direction="UP", setup_type="combined", btc_price=official, strike=mkt.strike,
        tau_s=500, entry_ask=0.5, fair_value=0.6, undervaluation=0.1, bull_score=80, bear_score=10, reversal_score=80,
        opportunity_score=80, btc_target=None, btc_invalidation=official + 1.0, projected_exit_bid=None, invalidation_bid=None,
        net_profit_est=0.1, downside_est=0.05, risk_reward=2.0, max_hold_s=1000,
    )
    q = contract_quote(hub.kalshi_book, "UP", 3, now, mkt.price_ranges)
    # the Coinbase price (px) is 23 ABOVE the official print; the official print is below the invalidation => it fires
    a = check_exits(sig, now, ctx.analysis, ctx.fv, q, mkt, eng.settings, True)
    assert a is not None and a.reason == "invalidation"
    # target: reached only when the OFFICIAL print reaches it (the Coinbase price already is above it)
    sig2 = dataclasses.replace(sig, id="e2", btc_invalidation=official - 500.0, btc_target=official + 10.0)
    a2 = check_exits(sig2, now, ctx.analysis, None, q, mkt, eng.settings, True)
    assert a2 is None or a2.reason != "btc_target"
    sig3 = dataclasses.replace(sig, id="e3", btc_invalidation=official - 500.0, btc_target=official - 0.5)
    a3 = check_exits(sig3, now, ctx.analysis, None, q, mkt, eng.settings, True)
    assert a3 is not None and a3.reason == "btc_target"


# --------------------------------------------------------------------------- candles endpoint: only official BRTI
def test_brti_candles_endpoint_has_no_coinbase_derived_history(tmp):
    s = make_settings(tmp)
    clock = SimClock(BASE + 700.0)
    hub = MarketDataHub(s, clock=clock)
    eng = Engine(s, clock=clock, hub=hub, publish=False)
    from backend.core.models import Trade

    for i in range(1200):  # 20 minutes of Coinbase history, NO official prints
        hub.on_btc_trade(Trade(BASE - 500 + i, 100_000.0 + i * 0.1, 0.1, "buy", f"t{i}"), recv_ts=BASE - 500 + i)
    r = eng.candles(60, 100)  # default source is the official BRTI
    assert r["source"] == "brti" and r["candles"] == [] and "history_shifted_until" not in r["meta"]
    assert eng.candles(60, 100, "coinbase")["candles"]  # the Coinbase series exists, but it is only available explicitly
    assert "not used for settlement" in eng.candles(60, 5, "coinbase")["meta"]["label"]
    # official prints then produce BRTI candles that are exactly those prints (a gap before them stays a gap)
    for i in range(300, 330):
        hub.on_brti_spot(float(BASE + i), 90_000.0 + i, recv_ts=float(BASE + i))
    out = eng.candles(1, 100)
    assert [c["close"] for c in out["candles"]] == [90_000.0 + i for i in range(300, 330)]


# --------------------------------------------------------------------------- mock mode never touches live data
def test_defaults_are_live_and_mock_paths_are_separate():
    assert Settings().app.data_mode == "live"
    yml = yaml.safe_load((ROOT_DIR / "config" / "settings.yaml").read_text(encoding="utf-8"))
    assert yml["app"]["data_mode"] == "live"
    live = Settings()
    mock = Settings().merged({"app": {"data_mode": "mock"}})
    assert sqlite_path_for(live) == ROOT_DIR / DEFAULT_SQLITE
    assert sqlite_path_for(mock) == ROOT_DIR / "data" / "btc_edge_mock.sqlite"
    assert sqlite_path_for(mock) != sqlite_path_for(live)
    custom = Settings().merged({"app": {"data_mode": "mock", "sqlite_path": "elsewhere/x.sqlite"}})
    assert sqlite_path_for(custom) == ROOT_DIR / "elsewhere" / "x.sqlite"  # an explicit path is respected


def test_mock_engine_create_uses_mock_sqlite_and_raw_mock(tmp, monkeypatch):
    import backend.api.engine as eg

    calls = {}
    real = eg.SqliteStore

    class Spy(real):  # type: ignore[misc,valid-type]
        def __init__(self, path):
            calls["sqlite"] = str(path)
            super().__init__(f"{tmp}/spy.sqlite")

    monkeypatch.setattr(eg, "SqliteStore", Spy)
    s = Settings().merged({"app": {"data_mode": "mock", "data_dir": tmp, "record_raw_events": True}})
    e = Engine.create(s)
    assert Path(calls["sqlite"]).name == "btc_edge_mock.sqlite"
    assert e.recorder is not None and Path(e.recorder.root).name == "raw_mock"
    assert e.history_root is None  # mock mode never reads the real recordings
    e.store.close()


def test_fixture_data_only_behind_the_fixture_flag():
    src = (ROOT_DIR / "frontend" / "src").rglob("*.ts*")
    users = []
    for f in src:
        t = f.read_text(encoding="utf-8")
        if "sampleState" in t or "sample_state" in t:
            users.append(f.name)
    assert set(users) <= {"sampleState.ts", "api.ts", "useLiveState.ts"}, users
    api = (ROOT_DIR / "frontend" / "src" / "api.ts").read_text(encoding="utf-8")
    assert "has('fixture')" in api and "FIXTURE ? (fixtureApi" in api, "the fixture switch must be an explicit ?fixture URL flag"
    live = (ROOT_DIR / "frontend" / "src" / "useLiveState.ts").read_text(encoding="utf-8")
    assert "if (FIXTURE) {" in live and live.count("fixtureState()") == 1
