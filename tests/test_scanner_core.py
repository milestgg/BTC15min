import math

import pytest

from backend.core.config import Settings
from backend.core.models import (
    AnalysisSnapshot, FactorContribution, IndicatorState, KalshiBook, KalshiMarket, OrderFlowState,
    ReversalScore, Signal, Sweep, Zone,
)
from backend.opportunity_scanner.exits import check_exits
from backend.opportunity_scanner.scanner import OpportunityScanner, evaluate_contract
from backend.opportunity_scanner.targets import atr_for, plan_levels, select_invalidation, select_target
from backend.pricing.execution import contract_quote
from backend.pricing.fair_value import compute_fair_value
from backend.pricing.projection import project_contract

S = Settings().merged({"exits": {"take_profit_enabled": False}})  # legacy tests: no TP capping
S_TP = Settings()  # take-profit enabled (default)
SIG = 0.5 / math.sqrt(365 * 86400)
T0 = 1_000_000.0
CLOSE = T0 + 480.0


def market(close=CLOSE, ticker="KX-1", strike=50000.0):
    return KalshiMarket(ticker=ticker, event_ticker="E", series_ticker="KXBTC15M", title="t", open_ts=close - 900, close_ts=close,
                        expected_expiration_ts=None, strike=strike, strike_type="greater_or_equal", status="active")


def score(direction, pts=82.0):
    return ReversalScore(direction=direction, score=pts, raw_score=pts, classification="Strong",
                         factors=[FactorContribution("sweep", 20, 25, True, ["swept sell-side lows and reclaimed"]),
                                  FactorContribution("orderflow", 9, 15, True, ["CVD turning up, bid wall"]),
                                  FactorContribution("fvg", 0, 10, True, ["none"])],
                         thesis="Bullish sweep reclaim with supportive flow")


def analysis(price=49960.0, bull=82.0, bear=10.0, ts=T0):
    return AnalysisSnapshot(
        ts=ts, price=price, regime="range", indicators={60: IndicatorState(60, atr=30.0)},
        sweeps=[Sweep(ts=ts - 20, direction="bullish", level_price=49940.0, level_kind="swing_low", extreme_price=49930.0,
                      timeframe=60, status="confirmed", quality=80.0)],
        nearest_support=Zone("support", 49900.0, 49910.0, 60.0),
        nearest_resistance=Zone("resistance", 50100.0, 50110.0, 60.0),
        bullish=score("bullish", bull), bearish=score("bearish", bear),
        targets_up=[{"price": 49965.0, "source": "fvg", "label": "too close"}, {"price": 50030.0, "source": "zone", "label": "R1"}],
        targets_down=[{"price": 49900.0, "source": "zone", "label": "S1"}],
    )


def book(yes=((0.22, 50),), no=((0.76, 30), (0.75, 30))):
    return KalshiBook("KX-1", T0, yes_bids=list(yes), no_bids=list(no))


def build(now=T0, ref=49960.0, an=None, bk=None, settings=S, mk=None):
    mk = mk or market()
    an = an or analysis(ts=now)
    bk = bk or book()
    fv = compute_fair_value(ref, mk.strike, now, mk.close_ts, SIG, [], settings.pricing, 0.0, True)
    projs = {}
    for d in ("UP", "DOWN"):
        tgt, src, inv = plan_levels(d, an, settings)
        q = contract_quote(bk, d, settings.scanner.depth_ticks, now)
        projs[d] = project_contract(d, ref, mk.strike, now, mk.close_ts, SIG, [], tgt, src, inv, q, settings, 0.0, True)
    return an, fv, bk, mk, projs


def test_targets_and_invalidation():
    an = analysis()
    assert atr_for(an, S) == 30.0
    t, src = select_target("UP", an, S)
    assert t == 50030.0 and "R1" in src  # 49965 is < 0.25*ATR=7.5 away
    assert select_target("DOWN", an, S)[0] == 49900.0
    assert select_invalidation("UP", an, S) == pytest.approx(49930.0 - 0.15 * 30)
    an2 = analysis()
    an2.sweeps = []
    assert select_invalidation("UP", an2, S) == pytest.approx(49900.0 - 4.5)
    assert select_invalidation("DOWN", an2, S) == pytest.approx(50110.0 + 4.5)
    an3 = analysis()
    an3.sweeps, an3.nearest_support, an3.indicators = [], None, {}
    assert select_invalidation("UP", an3, S) < an3.price
    assert atr_for(an3, S) == pytest.approx(49960 * 4e-4)


def test_strong_case_qualifies():
    an, fv, bk, mk, projs = build()
    q = contract_quote(bk, "UP", 2, T0)
    ev = evaluate_contract("UP", an, fv, q, bk, mk, projs["UP"], T0, S)
    assert q.ask == pytest.approx(0.24)
    assert ev.qualifies, ev.failed_gates
    assert ev.setup_type == "combined"
    assert ev.undervaluation == pytest.approx(ev.fair_value - 0.24) and ev.undervaluation > 0.05
    assert ev.net_upside > 0.05 and ev.risk_reward >= 2.0 and 75 <= ev.opportunity_score <= 100
    assert ev.projected_exit_bid == [p for p in projs["UP"].points if p.horizon_s == 60][0].exit_bid_up
    assert any("ask 0.24 vs model" in e and "undervalued" in e for e in ev.explanation)
    assert any("sweep" in e for e in ev.explanation)
    assert any("net +" in e for e in ev.explanation)
    assert set(ev.components) == {"reversal", "valuation", "upside", "liquidity", "time"}
    # DOWN side doesn't qualify
    qd = contract_quote(bk, "DOWN", 2, T0)
    evd = evaluate_contract("DOWN", an, fv, qd, bk, mk, projs["DOWN"], T0, S)
    assert not evd.qualifies and evd.failed_gates


def _ev(an=None, bk=None, now=T0, ref=49960.0, settings=S, mk=None, d="UP", **kw):
    an, fv, bk, mk, projs = build(now, ref, an, bk, settings, mk)
    q = contract_quote(bk, d, settings.scanner.depth_ticks, now)
    return evaluate_contract(d, an, fv, q, bk, mk, projs[d], now, settings, **kw)


def has(ev, text):
    return any(text in g for g in ev.failed_gates)


def test_each_gate_reported_individually():
    assert has(_ev(an=analysis(bull=50.0)), "reversal score 50 < min 70")
    assert has(_ev(ref=49900.0), "undervalued") or has(_ev(ref=49900.0), "overvalued")
    assert has(_ev(data_ok=False, data_reasons=["coinbase_l2 stale"]), "data not OK: coinbase_l2 stale")
    wide = book(yes=((0.18, 50),), no=((0.76, 30), (0.75, 30)))
    assert has(_ev(bk=wide), "spread 6.0¢ > max 3.0¢")
    thin = book(no=((0.76, 4),))
    assert has(_ev(bk=thin), "ask depth 4 < 10")
    assert has(_ev(mk=market(close=T0 + 100)), "time remaining 100s < min 180s")
    pricey = book(yes=((0.93, 50),), no=((0.06, 50),))
    assert has(_ev(bk=pricey), "outside [0.03, 0.90]")
    an = analysis()
    an.targets_up = []
    assert has(_ev(an=an), "no BTC target")
    lowrr = S.merged({"scanner": {"min_risk_reward": 50.0}})
    assert has(_ev(settings=lowrr), "risk/reward")
    hi = S.merged({"scanner": {"min_net_upside": 0.9, "min_net_upside_pct": 5.0}})
    assert has(_ev(settings=hi), "net upside")
    hi2 = S.merged({"scanner": {"min_opportunity_score": 99.9}})
    assert has(_ev(settings=hi2), "opportunity score")


def test_cheap_is_not_undervalued():
    # UP ask is only 5c but BTC is far below strike: model value ~0 -> overvalued, never "undervalued"
    cheap = book(yes=((0.03, 50),), no=((0.95, 50),))
    ev = _ev(bk=cheap, d="UP", ref=49700.0)
    assert ev.quote.ask == pytest.approx(0.05)
    assert ev.undervaluation < 0
    assert ev.setup_type in ("none", "reversal_opportunity")
    assert not ev.qualifies and has(ev, "overvalued")


def test_band_low_required_for_labels():
    an, fv, bk, mk, projs = build()
    q = contract_quote(bk, "UP", 2, T0)
    fv.p_up_low = 0.20  # low end below the 0.24 ask
    ev = evaluate_contract("UP", an, fv, q, bk, mk, projs["UP"], T0, S)
    assert ev.setup_type == "reversal_opportunity"
    fv.p_up_low = 0.30
    ev = evaluate_contract("UP", an, fv, q, bk, mk, projs["UP"], T0, S)
    assert ev.setup_type == "combined"
    ev2 = evaluate_contract("UP", analysis(bull=40.0), fv, q, bk, mk, projs["UP"], T0, S)
    assert ev2.setup_type == "settlement_undervaluation"


def test_step_dedupe_cooldown_and_no_trade():
    sc = OpportunityScanner(S)
    an, fv, bk, mk, projs = build()
    r = sc.step(T0, an, fv, bk, mk, projs, True, [], config_hash="abc")
    assert len(r.new_signals) == 1 and r.no_trade_reasons == []
    sig = r.new_signals[0]
    assert sig.direction == "UP" and sig.config_hash == "abc" and len(sig.id) == 32
    assert sig.entry_ask == pytest.approx(0.24) and sig.status == "active" and sig.max_hold_s == 120
    assert sig.bull_score == 82 and sig.btc_target == 50030.0
    # dedupe
    r2 = sc.step(T0 + 1, *build(T0 + 1)[:3], mk, build(T0 + 1)[4], True, [])
    assert not r2.new_signals
    assert any("active UP signal already open" in g for g in r2.evaluations["UP"].failed_gates)
    # exit then cooldown
    sc2 = OpportunityScanner(S)
    s1 = sc2.step(T0, an, fv, bk, mk, projs, True, []).new_signals[0]
    sc2._active.clear()
    r3 = sc2.step(T0 + 30, *build(T0 + 30)[:3], mk, build(T0 + 30)[4], True, [])
    assert not r3.new_signals and any("cooldown" in g for g in r3.evaluations["UP"].failed_gates)
    r4 = sc2.step(T0 + 91, *build(T0 + 91)[:3], mk, build(T0 + 91)[4], True, [])
    assert len(r4.new_signals) == 1 and r4.new_signals[0].id != s1.id


def test_no_signal_when_data_bad_and_no_trade_reasons():
    sc = OpportunityScanner(S)
    an, fv, bk, mk, projs = build()
    r = sc.step(T0, an, fv, bk, mk, projs, False, ["kalshi_book stale"])
    assert not r.new_signals
    assert r.no_trade_reasons[0].startswith("data not OK") and "kalshi_book stale" in r.no_trade_reasons[0]
    weak = analysis(bull=30, bear=20)
    r2 = OpportunityScanner(S).step(T0, weak, *build(an=weak)[1:4], build(an=weak)[4], True, [])
    assert r2.no_trade_reasons and all(x.startswith(("UP:", "DOWN:")) for x in r2.no_trade_reasons)
    assert any("reversal score" in x for x in r2.no_trade_reasons)


def test_market_change_expires_signals():
    sc = OpportunityScanner(S)
    an, fv, bk, mk, projs = build()
    s = sc.step(T0, an, fv, bk, mk, projs, True, []).new_signals[0]
    new_mk = market(close=CLOSE + 900, ticker="KX-2")
    sc.on_market_change(new_mk)
    assert s.status == "expired" and sc.active_signals() == []
    r = sc.step(T0 + 5, an, fv, bk, new_mk, projs, False, ["x"])
    assert s in r.updated_signals and s.exit_ts is not None


# ----------------------------------------------------------------- exits
def make_signal(direction="UP", **kw):
    d = dict(id="s1", ts=T0, ticker="KX-1", direction=direction, setup_type="combined", btc_price=49960.0, strike=50000.0, tau_s=480.0,
             entry_ask=0.24, fair_value=0.34, undervaluation=0.10, bull_score=80.0, bear_score=10.0, reversal_score=80.0,
             opportunity_score=85.0, btc_target=50030.0, btc_invalidation=49925.0, projected_exit_bid=0.55, invalidation_bid=0.10,
             net_profit_est=0.3, downside_est=0.14, risk_reward=2.1, max_hold_s=120.0)
    d.update(kw)
    return Signal(**d)


def _q(bid):
    from backend.core.models import ContractQuote
    return ContractQuote("UP", T0, bid, (bid or 0) + 0.02, spread=0.02)


def run_exit(sig=None, an=None, bid=0.30, now=T0 + 20, fvv=None, mk=None, data_ok=True):
    sig = sig or make_signal()
    an = an or analysis(ts=now)
    fvv = fvv or compute_fair_value(49960.0, 50000.0, now, CLOSE, SIG, [], S.pricing, 0.0, True)
    return check_exits(sig, now, an, fvv, _q(bid), mk or market(), S, data_ok)


def test_no_exit_baseline():
    assert run_exit() is None


def test_exit_reasons():
    assert run_exit(bid=0.56).reason == "target_bid"
    assert run_exit(an=analysis(price=50031.0)).reason == "btc_target"
    assert run_exit(an=analysis(price=49920.0)).reason == "invalidation"
    assert run_exit(an=analysis(bull=55.0), bid=0.25).reason == "reversal_decay"
    an = analysis()
    an.orderflow = OrderFlowState(obi=-0.5, cvd_slope=-3.0)
    assert run_exit(an=an, bid=0.25).reason == "orderflow_flip"
    assert run_exit(an=an) is None  # bid 0.30 nets > 0 after fees: the position is working, soft exits are paused
    an2 = analysis()
    an2.orderflow = OrderFlowState(obi=-0.5, cvd_slope=+3.0)  # CVD not against -> no flip
    assert run_exit(an=an2, bid=0.25) is None
    assert run_exit(bid=0.45).reason == "edge_lost"  # model ~0.33 < bid 0.45
    assert run_exit(now=T0 + 121, bid=0.25).reason == "max_hold"
    assert run_exit(mk=market(close=T0 + 60), now=T0 + 20).reason == "expiry"
    # DOWN mirror
    dn = make_signal("DOWN", btc_target=49900.0, btc_invalidation=50050.0, projected_exit_bid=0.9)
    assert run_exit(sig=dn, an=analysis(price=49899.0, bear=80.0)).reason == "btc_target"
    assert run_exit(sig=dn, an=analysis(price=50060.0)).reason == "invalidation"


def test_stale_data_only_time_exits():
    assert run_exit(an=analysis(price=49000.0), data_ok=False) is None
    assert run_exit(now=T0 + 130, data_ok=False, bid=0.25).reason == "max_hold"


def test_step_emits_one_exit_alert_per_signal():
    sc = OpportunityScanner(S)
    an, fv, bk, mk, projs = build()
    sig = sc.step(T0, an, fv, bk, mk, projs, True, []).new_signals[0]
    n_ts = T0 + 10
    an2 = analysis(price=50040.0, ts=n_ts)
    _, fv2, bk2, _, projs2 = build(n_ts, ref=50040.0, an=an2)
    r = sc.step(n_ts, an2, fv2, bk2, mk, projs2, True, [])
    assert [a.signal_id for a in r.exit_alerts] == [sig.id]
    assert sig.status == "exited" and sig.exit_reason == r.exit_alerts[0].reason and sig not in r.active_signals
    r2 = sc.step(n_ts + 1, an2, fv2, bk2, mk, projs2, True, [])
    assert r2.exit_alerts == []


# ----------------------------------------------------------------- take profit / percentage gates
from backend.core.models import ContractQuote
from backend.opportunity_scanner.scanner import take_profit_bid
from backend.pricing.fees import kalshi_fee, make_fee_fn

FEE = make_fee_fn(S.kalshi, 1.0)


def _tp_check(entry, qty=10, pct=0.40, ranges=None):
    efee = kalshi_fee(entry, qty) / qty
    tp = take_profit_bid(entry, efee, qty, pct, FEE, ranges)
    cost = entry + efee
    net = lambda p: p - cost - kalshi_fee(p, qty) / qty
    return tp, net, cost


def test_take_profit_bid_cheap_contract_fee_rounding():
    # entry 0.06 x10: entry fee ceil(0.07*10*.06*.94*100)=4c -> 0.004/ct, cost 0.064, need +0.0256 net
    tp, net, cost = _tp_check(0.06)
    assert tp == pytest.approx(0.097)
    assert net(tp) >= 0.40 * cost - 1e-9
    assert net(tp - 0.001) < 0.40 * cost  # lowest valid tick
    assert round(tp * 1000) == tp * 1000  # on the 0.1c grid


def test_take_profit_bid_tapered_ticks_and_cap():
    # mid-range prices live on the 1c grid
    tp, net, cost = _tp_check(0.24)
    assert tp == pytest.approx(round(tp, 2)) and net(tp) >= 0.40 * cost - 1e-9 and net(round(tp - 0.01, 2)) < 0.40 * cost
    # crossing 10c from below: result >= 0.10 must be on the 1c grid
    tp2, _, _ = _tp_check(0.07, pct=0.60)
    assert tp2 >= 0.10 and tp2 == pytest.approx(round(tp2, 2))
    # custom price ranges: 0.5c ticks everywhere
    rng = [{"start": "0", "end": "1", "step": "0.005"}]
    tp3, _, _ = _tp_check(0.06, ranges=rng)
    assert tp3 == pytest.approx(0.10) or tp3 == pytest.approx(0.095) or tp3 == pytest.approx(0.1)
    assert round(tp3 / 0.005) * 0.005 == pytest.approx(tp3)
    # cap
    assert take_profit_bid(0.80, 0.01, 10, 0.40, FEE) == 0.99


def _cheap_book(ask):
    """UP ask = 1 - best NO bid; bid 1c below the ask."""
    return KalshiBook("KX-1", T0, yes_bids=[(round(ask - 0.01, 3), 50)], no_bids=[(round(1 - ask, 3), 50)])


def _cheap_ev(ask, fair, settings, bull=82.0):
    mk = market()
    an = analysis(bull=bull, ts=T0)
    bk = _cheap_book(ask)
    fv = compute_fair_value(49960.0, mk.strike, T0, mk.close_ts, SIG, [], settings.pricing, 0.0, True)
    fv.p_up_low, fv.p_up_high = fair - 0.005, fair + 0.03
    fv.up_value = fair
    tgt, src, inv = plan_levels("UP", an, settings)
    q = contract_quote(bk, "UP", 2, T0)
    proj = project_contract("UP", 49960.0, mk.strike, T0, mk.close_ts, SIG, [], tgt, src, inv, q, settings, 0.0, True)
    for p in proj.points:  # deterministic generous projection so only the gates under test vary
        p.exit_bid_up = 0.30
    return evaluate_contract("UP", an, fv, q, bk, mk, proj, T0, settings)


def test_effective_exit_caps_at_take_profit():
    ev = _cheap_ev(0.06, 0.09, S_TP)
    assert ev.projected_exit_bid == pytest.approx(0.30)
    assert ev.take_profit_bid == pytest.approx(0.097)
    assert ev.effective_exit_bid == pytest.approx(0.097)
    cost = ev.quote.ask + 0.004
    assert ev.net_upside == pytest.approx(0.097 - cost - 0.007)
    assert ev.net_upside_pct == pytest.approx(ev.net_upside / cost) and ev.net_upside_pct >= 0.40
    # TP disabled -> projected exit is used
    off = _cheap_ev(0.06, 0.09, S)
    assert off.take_profit_bid is None and off.effective_exit_bid == pytest.approx(0.30) and off.net_upside > ev.net_upside
    # projected below TP -> projected wins
    low = Settings().merged({"exits": {"take_profit_pct": 5.0}})
    assert _cheap_ev(0.06, 0.09, low).effective_exit_bid == pytest.approx(0.30)


def test_percentage_gates_either_or():
    cfg = S_TP.merged({"scanner": {"min_undervaluation": 0.03, "min_undervaluation_pct": 0.25, "min_net_upside": 0.03,
                                   "min_net_upside_pct": 0.40, "min_risk_reward": 0.0, "min_opportunity_score": 0.0}})
    # cheap contract: 6c ask, fair 8c -> 2c (33%) < 3c but >= 25%  -> passes via %
    cheap = _cheap_ev(0.06, 0.08, cfg)
    assert cheap.undervaluation_pct == pytest.approx(0.02 / 0.06)
    assert not has(cheap, "undervalued") and not has(cheap, "net upside"), cheap.failed_gates
    # expensive contract: 60c ask, fair 64c -> 4c (6.7%) passes via cents
    cfg2 = cfg.merged({"exits": {"take_profit_enabled": False}})
    exp = _cheap_ev(0.60, 0.64, cfg2)
    assert not has(exp, "undervalued"), exp.failed_gates
    # both fail: message shows both thresholds
    bad = _cheap_ev(0.06, 0.07, cfg)
    msg = [g for g in bad.failed_gates if g.startswith("undervalued")]
    assert msg and "< min 3¢ or 25%" in msg[0] and "(" in msg[0] and "%)" in msg[0], bad.failed_gates
    tight = cfg.merged({"exits": {"take_profit_pct": 0.05}})
    nu = [g for g in _cheap_ev(0.06, 0.09, tight).failed_gates if g.startswith("net upside")]
    assert nu and "< min 3¢ or +40%" in nu[0] and "(+" in nu[0], nu


def test_opportunity_components_use_max_of_cents_and_pct():
    ev = _cheap_ev(0.06, 0.09, S_TP)
    sc = S_TP.scanner
    uv, nu = ev.undervaluation, ev.net_upside
    assert ev.components["valuation"] == pytest.approx(max(min(uv / sc.valuation_full_scale, 1), min(ev.undervaluation_pct / sc.valuation_full_scale_pct, 1)))
    assert ev.components["valuation"] > uv / sc.valuation_full_scale  # pct term dominates for a cheap contract
    assert ev.components["upside"] == pytest.approx(max(min(nu / sc.upside_full_scale, 1), min(ev.net_upside_pct / sc.upside_full_scale_pct, 1)))
    assert ev.components["upside"] > nu / sc.upside_full_scale


def test_setup_type_pct_display_rule():
    # 6c ask, fair 0.07 -> 1c under (<3c display min) but 16.7% >= 15% -> labelled; band low must still be >= ask
    ev = _cheap_ev(0.06, 0.07, S_TP)
    assert ev.setup_type == "combined"
    assert _cheap_ev(0.06, 0.065, S_TP).setup_type != "combined"  # 8% < 15% and 0.5c < 3c
    lowband = S_TP.merged({"scanner": {"undervaluation_display_min_pct": 0.9}})
    assert _cheap_ev(0.06, 0.07, lowband).setup_type != "combined"


def test_step_signal_carries_take_profit_and_exit_fires_first():
    sc = OpportunityScanner(S_TP.merged({"scanner": {"min_risk_reward": 0.0}}))
    an, fv, bk, mk, projs = build()
    sig = sc.step(T0, an, fv, bk, mk, projs, True, []).new_signals[0]
    assert sig.take_profit_bid is not None and sig.take_profit_pct == 0.40
    assert sig.effective_exit_bid == pytest.approx(min(sig.projected_exit_bid, sig.take_profit_bid))
    assert sig.net_upside_pct is not None and sig.undervaluation_pct is not None
    assert any(e.startswith("Take profit at") for e in sig.explanation)


def test_take_profit_exit_before_target_bid():
    sig = make_signal(take_profit_bid=0.40, take_profit_pct=0.40, projected_exit_bid=0.40)
    a = check_exits(sig, T0 + 20, analysis(ts=T0 + 20), None, _q(0.40), market(), S_TP, True)
    assert a.reason == "take_profit" and "Take-profit reached — trailing" in a.detail and "+40% net" in a.detail
    assert check_exits(sig, T0 + 20, analysis(ts=T0 + 20), None, _q(0.39), market(), S_TP, True) is None
    # expiry / invalidation outrank it
    assert check_exits(sig, T0 + 20, analysis(ts=T0 + 20), None, _q(0.40), market(close=T0 + 60), S_TP, True).reason == "expiry"
    assert check_exits(sig, T0 + 20, analysis(price=49920.0, ts=T0 + 20), None, _q(0.40), market(), S_TP, True).reason == "invalidation"
    # disabled
    off = S_TP.merged({"exits": {"take_profit_enabled": False}})
    assert check_exits(sig, T0 + 20, analysis(ts=T0 + 20), None, _q(0.40), market(), off, True).reason == "target_bid"
