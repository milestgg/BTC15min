"""Hold-to-settlement: hysteresis, suppression of discretionary exits, stop-loss still applies, settlement P&L, metrics."""

import pytest

from backend.core.config import Settings
from backend.core.models import ContractQuote, ExitAlert, FairValue, KalshiBook, PaperTrade
from backend.opportunity_scanner.exits import check_exits
from backend.paper_trading.metrics import compare_policies, compute_metrics
from backend.paper_trading.replay import parse_override
from backend.paper_trading.simulator import PaperTrader
from backend.pricing.hold import hold_confidence, hold_step
from tests import test_paper_policies as pp
from tests import test_scanner_core as sc

T0, CLOSE = pp.T0, pp.CLOSE
S = pp.S


def fv(p=0.95, low=None, high=None, now=T0 + 5):
    return FairValue(ts=now, ref_price=50010.0, strike=50000.0, tau_s=CLOSE - now, sigma_per_sec=1e-5, p_up=p,
                     p_up_low=p if low is None else low, p_up_high=p if high is None else high, up_value=p, down_value=1 - p,
                     delta_up_per_100=0.1, theta_up_per_min=0.0, mean_settlement=50010.0, sd_settlement=5.0,
                     in_averaging_window=False, observed_samples=0, basis=0.0, basis_known=True)


def tick(pt, now, bid=0.95, f=None, book=None, market=None):
    pt.on_tick(now, book if book is not None else pp.book(bid=bid, ask=min(0.99, bid + 0.01)), market or pp.mk(), None, "s", f)


def trade(pt, pol="full40"):
    return pp.by(pt)[pol]


# ------------------------------------------------------------------ pure helpers
def test_confidence_band_low_and_hysteresis_function():
    f = fv(p=0.95, low=0.86, high=0.99)
    assert hold_confidence(f, "UP", True) == 0.86 and hold_confidence(f, "UP", False) == 0.95
    assert hold_confidence(f, "DOWN", True) == pytest.approx(0.01) and hold_confidence(f, "DOWN", False) == pytest.approx(0.05)
    f2 = fv(p=0.05, low=0.01, high=0.14)
    assert hold_confidence(f2, "DOWN", True) == pytest.approx(0.86)  # lowest DOWN probability = 1 - p_up_high
    ex = S.exits
    assert not hold_step(False, 0.89, ex) and hold_step(False, 0.90, ex)
    assert hold_step(True, 0.75, ex) and hold_step(True, 0.80, ex) and not hold_step(True, 0.7499, ex)
    assert not hold_step(True, None, ex)
    assert not hold_step(True, 0.99, Settings().merged({"exits": {"hold_to_settle_enabled": False}}).exits)


def test_config_validation_and_settings_yaml_defaults():
    ex = Settings().exits
    assert ex.hold_to_settle_enabled and ex.hold_enter_prob == 0.90 and ex.hold_exit_prob == 0.75
    assert ex.hold_use_band_low and ex.hold_min_bid_check
    with pytest.raises(Exception):
        Settings().merged({"exits": {"hold_enter_prob": 0.6, "hold_exit_prob": 0.8}})


def test_replay_set_disables_hold():
    ov = parse_override("exits.hold_to_settle_enabled=false")
    assert ov == {"exits": {"hold_to_settle_enabled": False}}
    assert Settings().merged(ov).exits.hold_to_settle_enabled is False


# ------------------------------------------------------------------ trader: enter / leave with hysteresis
def test_enter_and_exit_hysteresis_on_trade():
    pt = pp.open_all()
    t = trade(pt)
    tick(pt, T0 + 2, bid=0.07, f=fv(0.89))
    assert not t.held_to_settle
    tick(pt, T0 + 3, bid=0.07, f=fv(0.93))
    assert t.held_to_settle and t.hold_entered_ts == T0 + 3 and t.hold_confidence_at_entry == pytest.approx(0.93)
    tick(pt, T0 + 4, bid=0.07, f=fv(0.80))  # between exit and enter thresholds: stays in HOLD
    assert t.held_to_settle and t.status == "open"
    tick(pt, T0 + 5, bid=0.07, f=fv(0.74))  # below hold_exit_prob: HOLD ends
    assert not t.held_to_settle and t.hold_exited_ts == T0 + 5 and t.hold_entered_ts == T0 + 3
    tick(pt, T0 + 6, bid=0.07, f=fv(0.80))  # 0.80 is below the enter threshold: does not re-enter
    assert not t.held_to_settle


def test_band_low_confidence_gates_entry_on_trade():
    pt = pp.open_all()
    tick(pt, T0 + 2, bid=0.30, f=fv(p=0.95, low=0.85))
    assert not any(t.held_to_settle for t in pt.all_trades())
    centre = pp.PaperTrader(Settings().merged({"paper": {"execution_delay_ms": 0}, "exits": {"hold_use_band_low": False}}))
    centre.on_signal(pp.sig(), T0)
    centre.on_tick(T0 + 1, pp.book(), pp.mk())
    tick(centre, T0 + 2, bid=0.30, f=fv(p=0.95, low=0.85))
    assert all(t.held_to_settle for t in centre.all_trades())


def test_no_hold_when_disabled_or_bid_below_stop_or_no_bid():
    off = PaperTrader(Settings().merged({"paper": {"execution_delay_ms": 0}, "exits": {"hold_to_settle_enabled": False, "trailing_enabled": False}}))
    off.on_signal(pp.sig(), T0)
    off.on_tick(T0 + 1, pp.book(), pp.mk())
    tick(off, T0 + 2, bid=0.97, f=fv(0.99))
    assert all(t.status == "closed" and t.exit_reason == "take_profit" for t in off.all_trades() if t.policy.startswith("full"))
    pt = pp.open_all()
    stop = trade(pt).stop_loss_bid
    assert stop is not None
    # a bid at/below the stop does not enter HOLD (the stop exit wins)
    tick(pt, T0 + 2, bid=stop, f=fv(0.99))
    assert all(t.status == "closed" and t.exit_reason == "stop_loss" for t in pt.all_trades())
    pt2 = pp.open_all()
    nob = KalshiBook("KX-1", T0, yes_bids=[], no_bids=[(0.94, 50)])
    tick(pt2, T0 + 2, f=fv(0.99), book=nob)  # no bid -> min-bid check keeps us out of HOLD
    assert not any(t.held_to_settle for t in pt2.all_trades())


# ------------------------------------------------------------------ suppression
def test_hold_suppresses_tp_max_hold_expiry_and_thesis_alerts():
    pt = pp.open_all()
    tick(pt, T0 + 2, bid=0.30, f=fv(0.95))
    assert all(t.held_to_settle for t in pt.all_trades())
    # take-profit levels of every policy are far below this bid: nothing sells (incl. trim/runner)
    tick(pt, T0 + 3, bid=0.96, f=fv(0.95))
    assert all(t.status == "open" for t in pt.all_trades())
    for reason in ("take_profit", "target_bid", "btc_target", "edge_lost", "reversal_decay", "orderflow_flip", "invalidation", "max_hold", "expiry"):
        pt.on_exit_alert(ExitAlert("s1", T0 + 4, reason, "x"), T0 + 4)
    tick(pt, T0 + 5, bid=0.96, f=fv(0.95))
    assert all(t.status == "open" for t in pt.all_trades())
    # inside the expiry buffer and past max_hold: still held
    tick(pt, CLOSE - 60, bid=0.96, f=fv(0.95))
    assert all(t.status == "open" for t in pt.all_trades())


def test_hold_end_resumes_normal_exits_immediately():
    pt = pp.open_all()
    tick(pt, T0 + 2, bid=0.30, f=fv(0.95))
    tick(pt, CLOSE - 60, bid=0.80, f=fv(0.95))
    assert all(t.status == "open" for t in pt.all_trades())
    tick(pt, CLOSE - 59, bid=0.80, f=fv(0.60))  # confidence collapsed: HOLD ends, expiry buffer is due -> sells
    assert all(t.status == "closed" and t.exit_reason in ("max_hold", "expiry") and not t.held_to_settle for t in pt.all_trades())


def test_max_hold_due_after_hold_ends_even_if_scanner_alert_was_suppressed():
    pt = pp.open_all()
    tick(pt, T0 + 2, bid=0.30, f=fv(0.95))
    tick(pt, T0 + 130, bid=0.30, f=fv(0.95))  # past signal max_hold (120 s): suppressed
    assert all(t.status == "open" for t in pt.all_trades())
    tick(pt, T0 + 131, bid=0.30, f=fv(0.70))
    assert all(t.status == "closed" and t.exit_reason == "max_hold" for t in pt.all_trades())


def test_stop_loss_still_fires_in_hold():
    pt = pp.open_all()
    tick(pt, T0 + 2, bid=0.60, f=fv(0.95))
    assert all(t.held_to_settle for t in pt.all_trades())
    stop = trade(pt).stop_loss_bid
    tick(pt, T0 + 3, bid=stop, f=fv(0.95))
    assert all(t.status == "closed" and t.exit_reason == "stop_loss" for t in pt.all_trades())
    assert all(t.pnl < 0 for t in pt.all_trades() if t.policy.startswith('full'))
    assert trade(pt, 'trim40_run80').exits[0]['reason'] == 'take_profit_trim'  # trim sold in HOLD; its remainder then hit the stop


def test_no_bid_before_final_window_stops_but_in_final_window_holds():
    nob = KalshiBook("KX-1", T0, yes_bids=[], no_bids=[(0.94, 50)])
    early = pp.open_all()
    tick(early, T0 + 2, bid=0.60, f=fv(0.95))
    tick(early, T0 + 10, f=fv(0.95), book=nob)
    tick(early, T0 + 14, f=fv(0.95), book=nob)  # 4 s without bids, tau ~ 470 s: stop (no bids) fires; nothing to sell into yet
    assert all("no bids" in t.note or t.status == "closed" for t in early.all_trades())
    late = pp.open_all()
    tick(late, T0 + 2, bid=0.60, f=fv(0.95))
    tick(late, CLOSE - 59, bid=0.60, f=fv(0.95))
    tick(late, CLOSE - 40, f=fv(0.95), book=nob)
    tick(late, CLOSE - 30, f=fv(0.95), book=nob)  # >3 s with no bids inside the 60 s window: held to settlement
    assert all(t.status == "open" and t.held_to_settle for t in late.all_trades())
    assert all("no bids in final settlement window" in t.note for t in late.all_trades())
    late.on_tick(CLOSE + 1, None, None, settle_estimate=50010.0)
    assert all(t.status == "closed" and t.exit_reason == "held_to_settlement" for t in late.all_trades())


# ------------------------------------------------------------------ settlement P&L
def test_settlement_pnl_win_and_loss_6c_x10():
    win = pp.open_all()
    tick(win, T0 + 2, bid=0.95, f=fv(0.97))
    win.on_tick(CLOSE + 1, None, None, settle_estimate=50010.0)
    t = trade(win)
    assert t.exit_reason == "held_to_settlement" and t.exit_price == 1.0 and t.exit_fee == 0.0 and t.held_to_settle
    assert t.pnl == pytest.approx(9.36)  # (1.00 - 0.06) * 10 - 0.04 entry fee, no settlement fee
    lose = pp.open_all()
    tick(lose, T0 + 2, bid=0.95, f=fv(0.97))
    lose.on_tick(CLOSE + 1, None, None, settle_estimate=49990.0)
    t = trade(lose)
    assert t.exit_reason == "held_to_settlement" and t.exit_price == 0.0
    assert t.pnl == pytest.approx(-0.64)  # -(0.60 + 0.04) = full entry cost


def test_held_trade_reconciled_to_kalshi_result():
    pt = pp.open_all()
    tick(pt, T0 + 2, bid=0.95, f=fv(0.97))
    pt.on_tick(CLOSE + 1, None, None, settle_estimate=49990.0)  # our value says loss
    assert pt.reconcile("KX-1", "yes", 50001.0) == len(pt.all_trades())
    t = trade(pt)
    assert t.exit_reason == "held_to_settlement" and t.pnl == pytest.approx(9.36) and "RECONCILED" in t.note


# ------------------------------------------------------------------ scanner-level exits
def _q(bid):
    return ContractQuote("UP", T0, bid, bid + 0.02, spread=0.02)


def test_check_exits_hold_suppresses_and_emits_events_but_stop_applies():
    s = sc.make_signal(stop_loss_bid=0.13, stop_loss_pct=0.5, take_profit_bid=0.40)
    ev: list = []
    now = T0 + 20
    a = check_exits(s, now, sc.analysis(ts=now), fv(0.95), _q(0.60), sc.market(), Settings(), True, hold_events=ev)
    assert a is None and s.hold_active and [e.reason for e in ev] == ["hold_start"]
    assert "95%" in ev[0].detail
    # take-profit level reached, past max hold, inside the expiry buffer: all suppressed
    a = check_exits(s, T0 + 400, sc.analysis(ts=T0 + 400), fv(0.95), _q(0.60), sc.market(close=T0 + 440), Settings(), True, hold_events=ev)
    assert a is None
    a = check_exits(s, T0 + 401, sc.analysis(ts=T0 + 401), fv(0.95), _q(0.13), sc.market(close=T0 + 440), Settings(), True, hold_events=ev)
    assert a is not None and a.reason == "stop_loss"
    a = check_exits(s, T0 + 402, sc.analysis(ts=T0 + 402), fv(0.5), _q(0.60), sc.market(close=T0 + 440), Settings(), True, hold_events=ev)
    assert [e.reason for e in ev] == ["hold_start", "hold_end"] and a is not None and a.reason == "expiry"


# ------------------------------------------------------------------ metrics
def _t(i, pnl, reason, policy="full40"):
    return PaperTrade(id=str(i), signal_id=str(i), ticker="K", direction="UP", setup_type="combined", opportunity_score=80.0, qty=10,
                      status="closed", entry_ts=1.0, entry_price=0.06, entry_fee=0.04, exit_ts=10.0 + i, exit_price=1.0, pnl=pnl,
                      exit_reason=reason, policy=policy, held_to_settle=reason == "held_to_settlement")


def test_metrics_held_columns():
    trs = [_t(1, 9.36, "held_to_settlement"), _t(2, -0.64, "held_to_settlement"), _t(3, 1.0, "take_profit"), _t(4, 0.5, "held_to_settlement", "full60")]
    m = compute_metrics([t for t in trs if t.policy == "full40"], 3)
    assert (m["held_count"], m["held_wins"], m["held_losses"]) == (2, 1, 1) and m["held_net_pnl"] == pytest.approx(8.72)
    rows = {r["policy"]: r for r in compare_policies(trs, ["full40", "full60", "full80"])}
    assert rows["full40"]["held_count"] == 2 and rows["full60"]["held_wins"] == 1 and rows["full80"]["held_count"] == 0


# ------------------------------------------------------------------ trim policies in HOLD mode
def _trim_hold_trade(bid_trim=0.96):
    pt = pp.open_all()
    tick(pt, T0 + 2, bid=0.07, f=fv(0.95))  # enter HOLD before TP1 is reached
    t = trade(pt, "trim40_run80")
    assert t.held_to_settle
    tick(pt, T0 + 3, bid=bid_trim, f=fv(0.95))  # TP1 reached while holding: the trim still sells
    return pt, t


def test_trim_fires_in_hold_and_full_policies_hold_everything():
    pt, t = _trim_hold_trade()
    assert t.status == "open" and len(t.exits) == 1 and t.exits[0]["reason"] == "take_profit_trim" and t.exits[0]["qty"] == 5
    assert t.held_to_settle  # runner still holding
    for pol in ("full40", "full60", "full80"):
        x = trade(pt, pol)
        assert x.status == "open" and not x.exits and x.held_to_settle
    tick(pt, T0 + 4, bid=0.99, f=fv(0.95))  # runner TP2 suppressed too
    assert t.status == "open" and len(t.exits) == 1


@pytest.mark.parametrize("settle,pnl", [(50010.0, 9.14), (49990.0, 4.14)])
def test_trim_then_runner_settlement_pnl(settle, pnl):
    pt, t = _trim_hold_trade()
    pt.on_tick(CLOSE + 1, None, None, settle_estimate=settle)
    assert t.status == "closed" and t.exit_reason == "held_to_settlement"
    assert [e["reason"] for e in t.exits] == ["take_profit_trim", "held_to_settlement"] and t.exits[1]["qty"] == 5 and t.exits[1]["fee"] == 0.0
    # trim: 5 x (0.96 - 0.06) minus its own fee ceil(1.344c)=2c; runner: 5 x (1|0 - 0.06); entry fee 4c
    assert t.pnl == pytest.approx(pnl)
    assert t.exit_fee == pytest.approx(0.02)


def test_trim_leg_kept_when_reconciling_held_runner():
    pt, t = _trim_hold_trade()
    pt.on_tick(CLOSE + 1, None, None, settle_estimate=49990.0)
    assert pt.reconcile("KX-1", "yes", 50001.0) >= 1
    assert t.pnl == pytest.approx(9.14) and t.exits[0]["avg_price"] == pytest.approx(0.96)


def test_runner_breakeven_stop_still_fires_in_hold():
    pt, t = _trim_hold_trade()
    be = pp.level(0.0, 5)
    tick(pt, T0 + 4, bid=be, f=fv(0.95))
    assert t.status == "closed" and t.exit_reason == "breakeven_stop"


def test_settles_before_tp1_whole_position_settles():
    pt = pp.open_all()
    tick(pt, T0 + 2, bid=0.07, f=fv(0.95))
    pt.on_tick(CLOSE + 1, None, None, settle_estimate=50010.0)
    t = trade(pt, "trim40_run80")
    assert t.exit_reason == "held_to_settlement" and len(t.exits) == 1 and t.exits[0]["qty"] == 10 and t.pnl == pytest.approx(9.36)
