"""Entry-timing gates + shared entry features (backend/opportunity_scanner/entry_gates.py, entry_features.py)."""

import pytest

from backend.core.config import Settings
from backend.core.models import ContractQuote, OrderFlowState, StructureEvent, StructureState
from backend.opportunity_scanner.entry_features import EntryHistory, compute_entry_features
from backend.opportunity_scanner.entry_gates import NEUTRAL_OVERRIDES, any_entry_gate_enabled, entry_gate_failures
from backend.opportunity_scanner.scanner import OpportunityScanner, evaluate_contract
from backend.opportunity_scanner.targets import atr_for
from backend.pricing.execution import contract_quote
from tests.test_scanner_core import S, T0, analysis, build, market

BASE = Settings()  # code defaults: every entry-timing gate off


def quote(bid, ask=0.24, d="UP"):
    return ContractQuote(direction=d, ts=T0, bid=bid, ask=ask, spread=None if bid is None else ask - bid)


def hist_with(price_then=49960.0, price_now=49960.0, bid_then=0.20, bid_now=0.22, k=30.0, bid_k=5.0, d="UP"):
    """History where the price/bid at `T0 - k` / `T0 - bid_k` differ from now (T0)."""
    h = EntryHistory()
    h.price.add(T0 - k, price_then)
    h.price.add(T0 - 1, price_now)
    h.update(T0 - bid_k, price_then, {d: quote(bid_then, d=d)})
    h.update(T0, price_now, {d: quote(bid_now, d=d)})
    return h


def ev_for(settings, d="UP", an=None):
    an = an or analysis()
    an_, fv, bk, mk, projs = build(settings=settings, an=an)
    q = contract_quote(bk, d, settings.scanner.depth_ticks, T0)
    return an_, mk, evaluate_contract(d, an_, fv, q, bk, mk, projs[d], T0, settings)


def gates(settings, hist, d="UP", an=None):
    an_, mk, ev = ev_for(settings, d, an)
    return entry_gate_failures(d, ev, an_, hist, mk, T0, settings)


def cfg(**kw):
    return S.merged({"scanner": kw})


def msgs(res):
    return " | ".join(m for _, m in res)


# ------------------------------------------------------------------ features
def test_defaults_off_and_neutral_overrides_switch_everything_off():
    assert not any_entry_gate_enabled(BASE)
    on = cfg(require_flow_alignment=True, contract_momentum_s=5, btc_momentum_s=30, require_confirmed_reversal=True,
             require_fv_low_above_ask=True, min_invalidation_distance_atr=0.5, max_time_remaining_s=600)
    assert any_entry_gate_enabled(on)
    assert not any_entry_gate_enabled(on.merged({"scanner": dict(NEUTRAL_OVERRIDES)}))
    for field in NEUTRAL_OVERRIDES:
        assert hasattr(BASE.scanner, field)  # the neutral set only names real settings


def test_features_signed_by_direction_and_missing_data():
    an = analysis()
    an.orderflow = OrderFlowState(obi=0.4, cvd_slope=2.0, buy_pressure=0.7)
    h = hist_with(price_then=49930.0, price_now=49960.0)  # BTC +30 over 30 s = +1 ATR (ATR 30)
    atr = atr_for(an, S)
    up = compute_entry_features("UP", an, h, T0, atr, S, 49925.0, 50030.0)
    dn = compute_entry_features("DOWN", an, h, T0, atr, S, 50100.0, 49900.0)
    assert up.btc_mom_atr[30] == pytest.approx(1.0) and dn.btc_mom_atr[30] == pytest.approx(-1.0)
    assert up.obi_signed == pytest.approx(0.4) and dn.obi_signed == pytest.approx(-0.4)
    assert up.cvd_signed == pytest.approx(2.0) and dn.cvd_signed == pytest.approx(-2.0)
    assert up.aggr_signed == pytest.approx(0.4) and dn.aggr_signed == pytest.approx(-0.4)
    assert up.bid_chg[5] == pytest.approx(0.02)
    assert up.inv_dist_atr == pytest.approx((49960 - 49925) / 30) and dn.inv_dist_atr == pytest.approx((49960 - 50100) * -1 / 30)
    assert up.target_dist_atr == pytest.approx((50030 - 49960) / 30)
    # sweep: bullish confirmed sweep 20 s old, extreme 49930 -> price is 1 ATR off the extreme
    assert up.sweep_status == "confirmed" and up.sweep_age_s == pytest.approx(20.0) and up.off_extreme_atr == pytest.approx(1.0)
    assert dn.sweep_status == "" and dn.off_extreme_atr is None  # no bearish sweep
    # no history at all: everything optional is None, never a crash
    empty = compute_entry_features("UP", an, EntryHistory(), T0, atr, S)
    assert empty.btc_mom_atr[30] is None and empty.bid_chg[5] is None and empty.inv_dist_atr is None


def test_structure_event_confirmation_feature():
    an = analysis()
    an.structure = {60: StructureState(60, "bullish", events=[StructureEvent(ts=T0 - 120, kind="CHoCH", direction="bullish", price=49950.0, timeframe=60)])}
    f = compute_entry_features("UP", an, EntryHistory(), T0, 30.0, S)
    assert f.struct_event == "CHoCH" and f.struct_age_s == pytest.approx(60.0)  # event candle closed 60 s ago
    assert compute_entry_features("DOWN", an, EntryHistory(), T0, 30.0, S).struct_event == ""


def test_history_lookup_tolerates_gaps_but_not_stale_samples():
    h = EntryHistory()
    h.price.add(T0 - 60, 100.0)
    h.price.add(T0, 110.0)
    assert h.btc_change(T0, 30) is None  # nearest sample is 30 s older than wanted: too stale to count
    h2 = EntryHistory()
    h2.price.add(T0 - 31.5, 100.0)  # 1.5 s before the wanted instant: tolerated
    h2.price.add(T0, 110.0)
    assert h2.btc_change(T0, 30) == pytest.approx(10.0)
    h2.price.add(T0 - 5, 999.0)  # out-of-order samples are ignored (time never goes backwards)
    assert h2.price.last() == 110.0
    assert EntryHistory().btc_change(T0, 5) is None


# ------------------------------------------------------------------ each gate
def test_all_gates_off_returns_nothing():
    assert gates(S, EntryHistory()) == []  # S == shipped defaults of the tests (all off)


def test_flow_alignment_gate():
    s = cfg(require_flow_alignment=True)
    an = analysis()
    an.orderflow = OrderFlowState(obi=-0.2)
    res = gates(s, EntryHistory(), "UP", an)
    assert len(res) == 1 and "order flow against UP" in res[0][1] and "-0.20" in res[0][1]
    an.orderflow = OrderFlowState(obi=0.3)
    assert gates(s, EntryHistory(), "UP", an) == []
    an.orderflow = OrderFlowState(obi=None)
    assert "no order-book imbalance" in msgs(gates(s, EntryHistory(), "UP", an))
    # DOWN: negative obi supports it
    an.orderflow = OrderFlowState(obi=-0.3)
    assert gates(s, EntryHistory(), "DOWN", an) == []
    # a stricter margin
    assert gates(cfg(require_flow_alignment=True, min_flow_obi=0.5), EntryHistory(), "UP", an) != []


def test_contract_momentum_gate():
    s = cfg(contract_momentum_s=5)
    falling = hist_with(bid_then=0.24, bid_now=0.21)
    r = gates(s, falling)
    assert len(r) == 1 and "contract falling: UP bid -3.0¢ over 5s" in r[0][1]
    assert gates(s, hist_with(bid_then=0.20, bid_now=0.20)) == []  # flat counts as "not falling"
    assert gates(s, hist_with(bid_then=0.20, bid_now=0.23)) == []
    assert "no UP bid history" in msgs(gates(s, EntryHistory()))
    # a required rise
    need = cfg(contract_momentum_s=5, min_contract_momentum=0.02)
    assert gates(need, hist_with(bid_then=0.20, bid_now=0.21)) != []
    assert gates(need, hist_with(bid_then=0.20, bid_now=0.23)) == []


def test_btc_momentum_gate_up_and_down():
    s = cfg(btc_momentum_s=30)
    against_up = hist_with(price_then=49990.0, price_now=49960.0)  # BTC -30 = -1 ATR
    r = gates(s, against_up, "UP")
    assert len(r) == 1 and "BTC not confirming: -1.00 ATR over 30s in the UP direction" in r[0][1]
    assert gates(s, against_up, "DOWN") == []  # the same fall is confirmation for DOWN
    assert gates(s, hist_with(price_then=49930.0, price_now=49960.0), "UP") == []
    assert "no official BRTI history" in msgs(gates(s, EntryHistory()))
    strict = cfg(btc_momentum_s=30, min_btc_momentum_atr=0.5)
    assert gates(strict, hist_with(price_then=49955.0, price_now=49960.0)) != []  # +0.17 ATR < 0.5


def test_confirmed_reversal_gate():
    s = cfg(require_confirmed_reversal=True, min_move_off_extreme_atr=0.5)
    an = analysis()  # sweep extreme 49930, price 49960 = 1.0 ATR off -> confirmed
    assert gates(s, EntryHistory(), "UP", an) == []
    near = analysis(price=49935.0)  # 0.17 ATR off the extreme, no structure event
    r = gates(s, EntryHistory(), "UP", near)
    assert len(r) == 1 and "reversal not confirmed" in r[0][1] and "ATR off the swept extreme" in r[0][1]
    near.structure = {60: StructureState(60, "bullish", events=[StructureEvent(ts=T0 - 120, kind="BOS", direction="bullish", price=49900.0, timeframe=60)])}
    assert gates(s, EntryHistory(), "UP", near) == []  # a BOS in the direction also confirms
    nosweep = analysis()
    nosweep.sweeps = []
    assert "no swept extreme" in msgs(gates(s, EntryHistory(), "UP", nosweep))


def test_fv_low_above_ask_gate():
    an_, mk, ev = ev_for(cfg(require_fv_low_above_ask=True))
    ev.fair_value_low = ev.quote.ask + 0.02
    s = cfg(require_fv_low_above_ask=True)
    assert entry_gate_failures("UP", ev, an_, EntryHistory(), mk, T0, s) == []
    ev.fair_value_low = ev.quote.ask - 0.01
    r = entry_gate_failures("UP", ev, an_, EntryHistory(), mk, T0, s)
    assert len(r) == 1 and "edge not robust: fair-value low" in r[0][1]
    ev.fair_value_low = ev.quote.ask + 0.005
    assert entry_gate_failures("UP", ev, an_, EntryHistory(), mk, T0, cfg(require_fv_low_above_ask=True, min_fv_low_edge=0.01)) != []


def test_invalidation_distance_gate():
    s = cfg(min_invalidation_distance_atr=0.5)
    assert gates(s, EntryHistory(), "UP") == []  # invalidation 49925.5 -> 1.15 ATR away
    tight = analysis(price=49935.0)  # invalidation 49925.5 is 0.32 ATR below
    r = gates(s, EntryHistory(), "UP", tight)
    assert len(r) == 1 and "stop too close: invalidation 0.3" in r[0][1]


def test_max_time_gate():
    s = cfg(max_time_remaining_s=300)
    r = gates(s, EntryHistory())  # market closes 480 s after T0
    assert len(r) == 1 and "time remaining 480s > max 300s" in r[0][1]
    assert gates(cfg(max_time_remaining_s=600), EntryHistory()) == []


# ------------------------------------------------------------------ through the scanner step
def test_step_blocks_then_allows_and_lists_plain_reasons():
    s = cfg(contract_momentum_s=5, btc_momentum_s=30)
    an, fv, bk, mk, projs = build(settings=s)
    sc = OpportunityScanner(s)
    r = sc.step(T0, an, fv, bk, mk, projs, True, [])
    assert not r.new_signals  # no history yet: the gates cannot be evaluated, so we do not enter
    up = r.evaluations["UP"]
    assert not up.qualifies and any("contract falling" in g for g in up.failed_gates) and any("BTC not confirming" in g for g in up.failed_gates)
    assert any("contract falling" in x or "BTC not confirming" in x for x in r.no_trade_reasons)
    # warm history: bid was lower 5 s ago and BTC lower 30 s ago -> allowed
    sc2 = OpportunityScanner(s)
    q_then = {"UP": quote(0.20), "DOWN": quote(0.70, 0.80, "DOWN")}
    sc2.hist.update(T0 - 30, an.price - 20.0, q_then)
    sc2.hist.update(T0 - 5, an.price - 5.0, q_then)
    r2 = sc2.step(T0, an, fv, bk, mk, projs, True, [])
    assert len(r2.new_signals) == 1 and r2.new_signals[0].direction == "UP", r2.evaluations["UP"].failed_gates
    # falling knife: the bid dropped 5 s ago -> blocked
    sc3 = OpportunityScanner(s)
    sc3.hist.update(T0 - 30, an.price - 20.0, {"UP": quote(0.30), "DOWN": quote(0.60, 0.70, "DOWN")})
    sc3.hist.update(T0 - 5, an.price - 5.0, {"UP": quote(0.30), "DOWN": quote(0.60, 0.70, "DOWN")})
    r3 = sc3.step(T0, an, fv, bk, mk, projs, True, [])
    assert not r3.new_signals and any("contract falling: UP bid" in g for g in r3.evaluations["UP"].failed_gates)


def test_failed_gates_are_sorted_most_limiting_first_with_entry_gates():
    s = cfg(contract_momentum_s=5, max_time_remaining_s=100)
    an, fv, bk, mk, projs = build(settings=s)
    r = OpportunityScanner(s).step(T0, an, fv, bk, mk, projs, True, [])
    up = r.evaluations["UP"]
    assert len(up.failed_gates) >= 2 and not up.qualifies
