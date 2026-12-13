"""Hard stop-loss: price math, scanner risk/reward, exit alerts, paper-trader own stop, metrics, config."""

import glob

import pytest
from pydantic import ValidationError

from backend.core.config import Settings
from backend.core.models import ContractQuote, ExitAlert, KalshiBook, PaperTrade
from backend.opportunity_scanner.exits import check_exits
from backend.opportunity_scanner.scanner import OpportunityScanner, evaluate_contract
from backend.paper_trading.metrics import compare_policies, compute_metrics
from backend.paper_trading.replay import load_profile
from backend.paper_trading.simulator import PaperTrader
from backend.pricing.execution import stop_loss_bid
from backend.pricing.fees import kalshi_fee, make_fee_fn
from tests import test_paper_policies as pp
from tests import test_scanner_core as sc

FEE = make_fee_fn(Settings().kalshi, 1.0)
T0, CLOSE = pp.T0, pp.CLOSE


def _loss_frac(entry, p, qty=10):
    cost = entry + kalshi_fee(entry, qty) / qty
    return (cost - (p - kalshi_fee(p, qty) / qty)) / cost


# ----------------------------------------------------------------- price math
def test_stop_loss_bid_worked_example_6c_x10():
    # entry fee ceil(0.07*10*.06*.94 = 3.948c) = 4c -> 0.4c/ct, cost 6.4c; stop at -50% => net proceeds <= 3.2c/ct.
    # exit fee at 3.5c x10 = ceil(2.36c) = 3c -> 0.3c/ct, so 3.5c - 0.3c = 3.2c: exactly -50%; 3.6c is only -48.4%.
    st = stop_loss_bid(0.06, 0.004, 10, 0.5, FEE)
    assert st == pytest.approx(0.035)
    assert _loss_frac(0.06, st) >= 0.5 - 1e-9
    assert _loss_frac(0.06, round(st + 0.001, 3)) < 0.5


@pytest.mark.parametrize("entry,pct", [(0.06, 0.5), (0.24, 0.5), (0.30, 0.35), (0.20, 0.5), (0.85, 0.5), (0.04, 0.8)])
def test_stop_loss_bid_is_highest_tick_with_required_loss(entry, pct):
    efee = kalshi_fee(entry, 10) / 10
    st = stop_loss_bid(entry, efee, 10, pct, FEE)
    assert _loss_frac(entry, st) >= pct - 1e-9 or st == pytest.approx(0.001)
    nxt = round(st + (0.01 if 0.10 - 1e-9 <= st <= 0.90 - 1e-9 else 0.001), 6)
    assert _loss_frac(entry, nxt) < pct  # no higher valid tick also loses >= pct


def test_stop_loss_bid_tapered_ticks_and_floor():
    st = stop_loss_bid(0.24, kalshi_fee(0.24, 10) / 10, 10, 0.5, FEE)
    assert st == pytest.approx(round(st, 2)) and 0.10 < st < 0.14  # 1c grid mid-range
    sub = stop_loss_bid(0.06, 0.004, 10, 0.5, FEE)
    assert round(sub * 1000) == pytest.approx(sub * 1000)  # 0.1c grid under 10c
    assert stop_loss_bid(0.001, 0.0, 10, 0.5, FEE) == pytest.approx(0.001)  # floor at the minimum tick
    rng = [{"start": "0", "end": "1", "step": "0.005"}]
    r = stop_loss_bid(0.06, 0.004, 10, 0.5, FEE, rng)
    assert round(r / 0.005) * 0.005 == pytest.approx(r) and _loss_frac(0.06, r) >= 0.5 - 1e-9


# ----------------------------------------------------------------- scanner: risk side + signal
def _ev(settings, inv="keep", ask=0.06):
    mk = sc.market()
    an = sc.analysis(ts=T0)
    bk = sc._cheap_book(ask)
    fv = sc.compute_fair_value(49960.0, mk.strike, T0, mk.close_ts, sc.SIG, [], settings.pricing, 0.0, True)
    fv.p_up_low, fv.p_up_high, fv.up_value = 0.085, 0.12, 0.09
    tgt, src, invl = sc.plan_levels("UP", an, settings)
    q = sc.contract_quote(bk, "UP", 2, T0)
    proj = sc.project_contract("UP", 49960.0, mk.strike, T0, mk.close_ts, sc.SIG, [], tgt, src, invl, q, settings, 0.0, True)
    for p in proj.points:
        p.exit_bid_up = 0.30
    if inv != "keep":
        proj.invalidation_bid = inv
    return evaluate_contract("UP", an, fv, q, bk, mk, proj, T0, settings)


def test_stop_caps_downside_and_replaces_missing_invalidation():
    on = Settings()
    off = on.merged({"exits": {"stop_loss_enabled": False}})
    # invalidation exit worth almost nothing: modeled loss would be ~whole stake; the stop caps it near -50%
    a = _ev(on, inv=0.001)
    b = _ev(off, inv=0.001)
    cost = 0.06 + 0.004
    assert a.stop_loss_bid == pytest.approx(0.035) and b.stop_loss_bid is None
    assert a.downside == pytest.approx(cost - (0.035 - 0.003))
    assert b.downside > a.downside and a.risk_reward > b.risk_reward
    # invalidation exit tighter (higher) than the stop -> invalidation drives risk
    c = _ev(on, inv=0.05)
    assert c.downside == pytest.approx(cost - (0.05 - kalshi_fee(0.05, 10) / 10))
    # no invalidation bid: stop enabled -> still has risk/reward; disabled -> gate fails
    d = _ev(on, inv=None)
    assert d.risk_reward is not None and d.downside == pytest.approx(a.downside)
    assert not any("risk/reward unavailable" in g for g in d.failed_gates)
    e = _ev(off, inv=None)
    assert e.risk_reward is None and any("risk/reward unavailable" in g for g in e.failed_gates)
    assert any(x == "Stop loss at 3.5¢ (−50% after fees)" for x in a.explanation)


def test_scanner_signal_carries_stop():
    s = OpportunityScanner(Settings().merged({"scanner": {"min_risk_reward": 0.0}}))
    an, fv, bk, mk, projs = sc.build(settings=Settings())
    sig = s.step(T0, an, fv, bk, mk, projs, True, []).new_signals[0]
    assert sig.stop_loss_bid is not None and sig.stop_loss_pct == 0.5
    assert any(e.startswith("Stop loss at") for e in sig.explanation)


# ----------------------------------------------------------------- exits
def _stop_sig(**kw):
    return sc.make_signal(stop_loss_bid=0.13, stop_loss_pct=0.5, take_profit_bid=0.40, **kw)


def _chk(sig, bid, now=T0 + 20, an=None, mk=None, data_ok=True, defensive_only=False):
    q = ContractQuote("UP", now, bid, (bid or 0) + 0.02, spread=0.02)
    return check_exits(sig, now, an or sc.analysis(ts=now), None, q, mk or sc.market(), Settings(), data_ok, defensive_only)


def test_stop_loss_exit_fires_before_invalidation_and_after_expiry():
    broken = sc.analysis(price=49920.0, ts=T0 + 20)  # BTC through invalidation
    a = _chk(_stop_sig(), 0.13, an=broken)
    assert a.reason == "stop_loss" and "Bid 0.130 ≤ stop 0.130 (−50% net)" in a.detail
    assert _chk(_stop_sig(), 0.14, an=broken).reason == "invalidation"  # above stop -> invalidation as before
    assert _chk(_stop_sig(), 0.13, mk=sc.market(close=T0 + 60)).reason == "expiry"  # expiry first
    assert _chk(_stop_sig(), 0.13, defensive_only=True).reason == "stop_loss"  # defensive
    assert _chk(_stop_sig(), 0.13, data_ok=False).reason == "stop_loss"  # needs only the book
    assert _chk(_stop_sig(), 0.14) is None
    off = Settings().merged({"exits": {"stop_loss_enabled": False}})
    q = ContractQuote("UP", T0, 0.13, 0.15, spread=0.02)
    assert check_exits(_stop_sig(), T0 + 20, sc.analysis(ts=T0 + 20), None, q, sc.market(), off, True) is None


def test_stop_loss_when_no_bids_for_3s():
    sig = _stop_sig()
    assert _chk(sig, None, now=T0 + 20) is None  # clock starts
    assert _chk(sig, None, now=T0 + 22) is None
    a = _chk(sig, None, now=T0 + 23)
    assert a.reason == "stop_loss" and "no bids" in a.detail
    # a bid in between resets the clock
    sig2 = _stop_sig()
    _chk(sig2, None, now=T0 + 20)
    assert _chk(sig2, 0.30, now=T0 + 22) is None
    assert _chk(sig2, None, now=T0 + 24) is None and _chk(sig2, None, now=T0 + 26) is None
    assert _chk(sig2, None, now=T0 + 27).reason == "stop_loss"


# ----------------------------------------------------------------- paper trader
def test_scanner_stop_alert_closes_all_policies():
    t = pp.open_all()
    t.on_exit_alert(ExitAlert("s1", T0 + 2, "stop_loss", "x"), T0 + 2)
    t.on_tick(T0 + 3, pp.book(bid=0.04, ask=0.05), pp.mk())
    ts = pp.by(t)
    assert len(ts) == 4 and all(x.status == "closed" and x.exit_reason == "stop_loss" for x in ts.values())


def test_trade_checks_its_own_stop_without_scanner():
    t = pp.open_all()  # no scanner alert is ever delivered
    assert all(x.stop_loss_bid == pytest.approx(0.035) for x in t.all_trades())
    t.on_tick(T0 + 2, pp.book(bid=0.036, ask=0.04), pp.mk())
    assert all(x.status == "open" for x in t.all_trades())
    t.on_tick(T0 + 3, pp.book(bid=0.035, ask=0.04), pp.mk())
    ts = pp.by(t)
    assert all(x.status == "closed" and x.exit_reason == "stop_loss" for x in ts.values())
    for x in ts.values():
        loss = -x.pnl / (0.06 * 10 + 0.04)
        assert 0.49 < loss < 0.60  # capped near -50% (exit fee included), nowhere near -100%


def test_stop_gap_walks_the_bids_and_slips():
    t = pp.open_all()
    t.on_tick(T0 + 2, KalshiBook("KX-1", T0, yes_bids=[(0.02, 4), (0.01, 50)], no_bids=[(0.96, 50)]), pp.mk())
    x = pp.by(t)["full40"]
    assert x.status == "closed" and x.exit_reason == "stop_loss"
    assert x.exit_price == pytest.approx((4 * 0.02 + 6 * 0.01) / 10)  # gap: fills below the stop price


def test_trade_stop_when_no_bids_for_3s():
    t = pp.open_all()
    nob = KalshiBook("KX-1", T0, yes_bids=[], no_bids=[(0.94, 50)])
    t.on_tick(T0 + 2, nob, pp.mk())
    t.on_tick(T0 + 4, nob, pp.mk())
    assert all(x.status == "open" for x in t.all_trades())
    t.on_tick(T0 + 5, nob, pp.mk())  # 3 s with no bid: stop order placed, nothing to sell into yet
    assert all(x.status == "open" for x in t.all_trades())
    t.on_tick(T0 + 6, pp.book(bid=0.02, ask=0.04), pp.mk())  # bids reappear -> sold
    assert all(x.status == "closed" and x.exit_reason == "stop_loss" for x in t.all_trades())


def test_policy_trades_exit_at_expiry_buffer_and_settled_no_exit_is_logged():
    t = pp.open_all()
    t.on_tick(CLOSE - 60, pp.book(bid=0.05, ask=0.06), pp.mk())  # inside the 75 s buffer, no scanner help
    assert all(x.status == "closed" and x.exit_reason == "expiry" for x in t.all_trades())
    # no bids to sell into at all -> reaches settlement -> flagged
    t2 = pp.open_all()
    nob = KalshiBook("KX-1", T0, yes_bids=[], no_bids=[(0.94, 50)])
    t2.on_tick(CLOSE - 60, nob, pp.mk())
    t2.on_tick(CLOSE + 1, None, None, settle_estimate=49990.0)
    assert all(x.status == "closed" and x.exit_reason == "settled_no_exit" and x.exit_price == 0.0 for x in t2.all_trades())
    assert all("NO EXIT" in x.note for x in t2.all_trades())


def test_trim_runner_uses_tighter_of_breakeven_and_stop():
    # breakeven on: breakeven (higher) is tighter than the stop
    t = pp.open_all()
    t.on_tick(T0 + 2, pp.book(bid=pp.level(0.40, 5)), pp.mk())
    be = pp.level(0.0, 5)
    assert by_pol(t).stop_loss_bid < be
    t.on_tick(T0 + 3, pp.book(bid=be, ask=be + 0.01), pp.mk())
    r = by_pol(t)
    assert r.status == "closed" and r.exit_reason == "breakeven_stop"
    # breakeven off: only the hard stop protects the runner
    st = Settings().merged({"paper": {"execution_delay_ms": 0, "exit_policies": [
        {"name": "trim40_run80", "tp_pct": 0.4, "trim_fraction": 0.5, "runner_tp_pct": 0.8, "runner_breakeven_stop": False}],
        "primary_policy": "trim40_run80"}})
    t2 = pp.open_all(st)
    t2.on_tick(T0 + 2, pp.book(bid=pp.level(0.40, 5)), pp.mk())
    t2.on_tick(T0 + 3, pp.book(bid=0.05, ask=0.06), pp.mk())
    assert all(x.status == "open" for x in t2.all_trades())
    t2.on_tick(T0 + 4, pp.book(bid=0.035, ask=0.06), pp.mk())
    x = t2.all_trades()[0]
    assert x.status == "closed" and x.exit_reason == "stop_loss"


def by_pol(t):
    return pp.by(t)["trim40_run80"]


# ----------------------------------------------------------------- metrics
def _t(i, entry, pnl, reason, policy="full40", fee=0.04):
    return PaperTrade(id=str(i), signal_id=str(i), ticker="T", direction="UP", setup_type="combined", opportunity_score=80.0, qty=10,
                      status="closed", entry_price=entry, entry_fee=fee, pnl=pnl, exit_ts=float(i), exit_reason=reason, policy=policy,
                      exits=[{"reason": reason}])


def test_metrics_max_loss_pct_and_stopped_out():
    trades = [_t(1, 0.06, 0.5, "take_profit"), _t(2, 0.06, -0.32, "stop_loss"), _t(3, 0.10, -0.30, "stop_loss"),
              _t(4, 0.06, -0.10, "invalidation", policy="full60")]
    m = compute_metrics([t for t in trades if t.policy == "full40"], 3)
    assert m["stopped_out"] == 2
    assert m["max_loss_pct"] == pytest.approx(0.32 / 0.64)  # worst: -0.32 on cost 0.64
    rows = {r["policy"]: r for r in compare_policies(trades, ["full40", "full60"])}
    assert rows["full40"]["stopped_out"] == 2 and rows["full40"]["max_loss_pct"] == pytest.approx(0.5)
    assert rows["full60"]["stopped_out"] == 0 and rows["full60"]["max_loss_pct"] == pytest.approx(0.10 / 0.64)
    assert compute_metrics([], 0)["max_loss_pct"] == 0.0


# ----------------------------------------------------------------- config / profiles
def test_stop_config_validation_and_warning():
    s = Settings()
    assert s.exits.stop_loss_enabled and s.exits.stop_loss_pct == 0.5 and s.config_warnings() == []
    for bad in (0.0, 1.0, 1.5, -0.1):
        with pytest.raises(ValidationError):
            s.merged({"exits": {"stop_loss_pct": bad}})
    assert any("stop_loss_enabled" in w for w in s.merged({"exits": {"stop_loss_enabled": False}}).config_warnings())


def test_every_replay_profile_inherits_the_stop():
    paths = glob.glob("config/profiles/*.yaml")
    assert len(paths) >= 4
    for p in paths:
        _, over = load_profile(p)
        assert "stop_loss_pct" not in (over.get("exits") or {}) and "stop_loss_enabled" not in (over.get("exits") or {})
        st = Settings().merged(over)
        assert st.exits.stop_loss_enabled and st.exits.stop_loss_pct == 0.5, p
