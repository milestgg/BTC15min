"""Trailing take-profit: arms at +10% net, floor = breakeven then the policy TP bid, trail = peak - giveback, confirm timer,
trim at the trigger + wider runner trail, HOLD / max_hold / expiry interplay, replay flag."""

import pytest

from backend.core.config import Settings
from backend.core.models import ExitAlert
from backend.paper_trading.replay import parse_override
from backend.paper_trading.simulator import PaperTrader
from backend.pricing.execution import take_profit_bid
from backend.pricing.fees import kalshi_fee, make_fee_fn
from tests import test_hold_to_settle as hh
from tests import test_paper_policies as pp

T0 = pp.T0
FULL40 = {"name": "full40", "tp_pct": 0.40, "trim_fraction": 0.0, "runner_tp_pct": None, "runner_breakeven_stop": False}
TRIM = {"name": "trim40_run80", "tp_pct": 0.40, "trim_fraction": 0.5, "runner_tp_pct": 0.80, "runner_breakeven_stop": True}


def cfg(policy=FULL40, **ex):
    return Settings().merged({"paper": {"execution_delay_ms": 0, "exit_policies": [policy], "primary_policy": policy["name"]}, "exits": ex})


FEE = make_fee_fn(Settings().kalshi, 1.0)


def lvl(entry, pct, qty=10):
    return take_profit_bid(entry, kalshi_fee(entry, 10) / 10, qty, pct, FEE)


def opened(settings, entry=0.20):
    pt = PaperTrader(settings)
    pt.on_signal(pp.sig(ask=entry), T0)
    pt.on_tick(T0 + 1, pp.book(bid=round(entry - 0.01, 3), ask=entry), pp.mk())
    return pt, pt.all_trades()[0]


def tk(pt, t, bid, spread=0.01, market=None, f=None):
    pt.on_tick(T0 + t, pp.book(bid=bid, ask=round(bid + spread, 3)), market or pp.mk(), None, "s", f)


def test_levels_for_the_worked_entry():
    assert (lvl(0.20, 0.0), lvl(0.20, 0.10), lvl(0.20, 0.40)) == (0.23, 0.25, 0.32)


def test_arms_at_ten_percent_net_and_fixed_tp_never_sells():
    pt, t = opened(cfg())
    tk(pt, 2, 0.24)
    assert not t.trailing
    tk(pt, 3, 0.25)
    assert t.trailing and t.trailing_armed_ts == T0 + 3 and t.status == "open"
    for i, b in enumerate((0.32, 0.40, 0.50)):  # the policy TP (+40%) and beyond: nothing is sold
        tk(pt, 4 + i, b)
    assert t.status == "open" and t.peak_bid == 0.50 and t.exits == []


def test_user_example_20_to_60_sells_at_50_after_confirm():
    pt, t = opened(cfg())
    for i, b in enumerate((0.25, 0.32, 0.45, 0.60)):
        tk(pt, 2 + i, b)
    assert t.peak_bid == 0.60 and t.trail_bid == pytest.approx(0.50) and t.trail_floor_bid == pytest.approx(0.32)
    tk(pt, 6, 0.51)
    assert t.status == "open"
    tk(pt, 7, 0.50)
    tk(pt, 8, 0.50)
    assert t.status == "open"  # confirm_s = 2.0 not elapsed
    tk(pt, 9, 0.50)
    assert t.status == "closed" and t.exit_reason == "trailing_take_profit" and t.exit_price == pytest.approx(0.50)
    assert "peak 60c -> sold 50c (gave back 25% of gain)" in t.note


def test_floor_is_breakeven_before_tp_then_the_tp_bid():
    pt, t = opened(cfg())
    tk(pt, 2, 0.25)
    assert t.trail_floor_bid == pytest.approx(0.23) and t.trail_bid == pytest.approx(0.23)
    tk(pt, 3, 0.33)  # reaches the +40% level (0.32): floor lifts
    assert t.trail_floor_bid == pytest.approx(0.32)
    tk(pt, 4, 0.31)  # one tick below the floor: immediate sale, no confirm wait
    assert t.status == "closed" and t.exit_reason == "trailing_take_profit"


def test_immediate_exit_one_tick_below_breakeven_floor_but_not_at_floor():
    pt, t = opened(cfg())
    tk(pt, 2, 0.25)
    tk(pt, 3, 0.23)  # at the floor: needs the 2 s confirmation
    assert t.status == "open"
    tk(pt, 4, 0.22)  # floor - 1 tick: immediate
    assert t.status == "closed" and t.exit_reason == "trailing_take_profit"


def test_giveback_math_on_cheap_contract_and_tick_snapping():
    pt, t = opened(cfg(), entry=0.06)
    for i, b in enumerate((0.08, 0.09)):
        tk(pt, 2 + i, b)
    # peak 9c: 25% of 3c = 0.75c < min(3 ticks=0.3c, spread 1c) -> giveback 1c (spread) -> 8c
    assert t.trail_bid == pytest.approx(0.08)
    tk(pt, 4, 0.15)  # 1c grid above 10c: gain 9c -> 2.25c < 3 ticks (3c) -> 12c
    assert t.trail_bid == pytest.approx(0.12)


def test_min_giveback_uses_spread_and_snaps_up():
    pt, t = opened(cfg())
    tk(pt, 2, 0.25)
    tk(pt, 3, 0.45)  # gain 25c -> 6.25c giveback -> 38.75c -> snapped UP to the 1c grid
    assert t.trail_bid == pytest.approx(0.39)
    pt2, t2 = opened(cfg())
    tk(pt2, 2, 0.25, spread=0.10)
    tk(pt2, 3, 0.45, spread=0.10)  # wide spread: giveback = spread 10c -> 35c
    assert t2.trail_bid == pytest.approx(0.35)


def test_confirm_timer_resets_on_flicker():
    pt, t = opened(cfg())
    for i, b in enumerate((0.25, 0.32, 0.45, 0.60)):
        tk(pt, 2 + i, b)
    tk(pt, 6, 0.50)
    tk(pt, 7, 0.52)  # back above the trail: timer reset
    tk(pt, 8, 0.50)
    tk(pt, 9, 0.50)
    assert t.status == "open"
    tk(pt, 10, 0.50)
    assert t.status == "closed" and t.exit_reason == "trailing_take_profit"


def test_trim_sells_at_trigger_then_runner_trails_wider_with_floor():
    pt, t = opened(cfg(TRIM))
    for i, b in enumerate((0.25, 0.32, 0.45, 0.60)):
        tk(pt, 2 + i, b)
    assert t.status == "open" and t.exits == []  # no trim at TP1
    tk(pt, 6, 0.50)
    tk(pt, 7, 0.50)
    tk(pt, 8, 0.50)  # trim fraction sold at the trail trigger
    assert t.status == "open" and len(t.exits) == 1 and t.exits[0]["qty"] == 5 and t.exits[0]["reason"] == "trailing_take_profit"
    tk(pt, 9, 0.70)  # runner peak keeps updating; giveback 40% of 50c = 20c
    assert t.peak_bid == 0.70 and t.trail_bid == pytest.approx(0.50)
    assert t.trail_floor_bid == pytest.approx(lvl(0.20, 0.80, 5))  # runner TP level was reached -> floor
    tk(pt, 10, 0.50)
    tk(pt, 11, 0.50)
    tk(pt, 12, 0.50)
    assert t.status == "closed" and len(t.exits) == 2 and t.exit_reason == "trailing_take_profit"


def test_hold_suppresses_trailing_and_it_resumes_with_the_recorded_peak():
    pt, t = opened(cfg())
    tk(pt, 2, 0.30)
    tk(pt, 3, 0.60)
    tk(pt, 4, 0.60, f=hh.fv(p=0.99, low=0.95))  # HOLD (>= 90% ITM)
    assert t.held_to_settle
    for i in range(5, 10):
        tk(pt, i, 0.40, f=hh.fv(p=0.99, low=0.95))  # far below the trail (50c) for 5 s: no sale in HOLD
    assert t.status == "open"
    tk(pt, 10, 0.40, f=hh.fv(p=0.5, low=0.4, high=0.6))  # HOLD ends -> trail from the recorded 60c peak
    assert t.peak_bid == 0.60 and not t.held_to_settle
    tk(pt, 11, 0.40, f=hh.fv(p=0.5, low=0.4, high=0.6))
    tk(pt, 13, 0.40, f=hh.fv(p=0.5, low=0.4, high=0.6))
    assert t.status == "closed" and t.exit_reason == "trailing_take_profit"


def test_max_hold_and_soft_exits_do_not_cut_an_armed_trade_but_expiry_does():
    pt, t = opened(cfg())
    tk(pt, 2, 0.40)
    for r in ("max_hold", "reversal_decay", "orderflow_flip"):
        pt.on_exit_alert(ExitAlert("s1", T0 + 3, r, "x"), T0 + 3)
    tk(pt, 3, 0.40)
    assert t.status == "open"
    tk(pt, 4, 0.40, market=pp.mk(close=T0 + 4 + 60))  # inside the 75 s expiry buffer
    assert t.status == "closed" and t.exit_reason == "expiry"


def test_hard_stop_and_breakeven_floor_still_close_first():
    pt, t = opened(cfg())
    tk(pt, 2, 0.04)  # crash: hard stop-loss
    assert t.status == "closed" and t.exit_reason == "stop_loss"


def test_trailing_disabled_restores_fixed_take_profit():
    ov = {}
    ov = parse_override("exits.trailing_enabled=false")
    assert Settings().merged(ov).exits.trailing_enabled is False
    pt, t = opened(cfg(trailing_enabled=False))
    tk(pt, 2, 0.32)
    assert t.status == "closed" and t.exit_reason == "take_profit" and not t.trailing


# ---------------------------------------------------------------- headroom-scaled arm threshold
ARM = dict(trail_arm_pct=0.25, trail_arm_headroom_frac=0.35, trail_arm_min_pct=0.06)


def eff_arm(entry, **over):
    pt, t = opened(cfg(**{**ARM, **over}), entry=entry)
    ex = pt.settings.exits
    return min(ex.trail_arm_pct, pt._headroom_cap_pct(t, pt.ctx_of(t.id), t.qty)), pt, t


def test_arm_threshold_scales_with_headroom():
    a78, _, _ = eff_arm(0.78)
    a63, _, _ = eff_arm(0.63)
    a25, _, _ = eff_arm(0.25)
    a06, _, _ = eff_arm(0.06)
    assert 0.08 < a78 < 0.095  # ~ +8.8%: max net gain ~ +25% x 0.35
    assert a78 < a63 < 0.25
    assert a63 == pytest.approx(0.35 * (0.99 - 0.63 - 0.0143) / 0.6443, abs=0.03)
    assert a25 == pytest.approx(0.25) and a06 == pytest.approx(0.25)  # cheap entries keep the full 25% arm


def test_arm_floor_min_pct():
    a, _, _ = eff_arm(0.93)  # max net gain ~ +5%: 0.35 x 5% would be < 6%
    assert a == pytest.approx(0.06)
    a2, _, _ = eff_arm(0.78, trail_arm_min_pct=0.20)
    assert a2 == pytest.approx(0.20)


def test_entry_078_arms_at_headroom_level_not_025():
    a, pt, t = eff_arm(0.78)
    level_bid = lvl(0.78, a)
    assert level_bid < 0.90
    tk(pt, 2, round(level_bid - 0.01, 3))
    assert not t.trailing
    tk(pt, 3, level_bid)
    assert t.trailing and t.trailing_armed_ts == T0 + 3


def test_replay_like_078_peak_091_falls_sells_near_088_not_077():
    pt, t = opened(cfg(**ARM), entry=0.78)
    for i, b in enumerate((0.80, 0.85, 0.88, 0.90, 0.912)):
        tk(pt, 2 + i, b)
    assert t.trailing and t.peak_bid == 0.912 and t.status == "open"
    assert 0.875 <= t.trail_bid <= 0.89  # 25% of the 13.2c gain = 3.3c (min 5 ticks / spread: 1c) -> ~0.88
    for i, b in enumerate((0.89, 0.88, 0.88, 0.88, 0.80, 0.77)):
        tk(pt, 8 + i, b)
        if t.status == "closed":
            break
    assert t.status == "closed" and t.exit_reason == "trailing_take_profit"
    assert 0.87 <= t.exit_price <= 0.89


def test_cheap_entry_still_uses_25_arm():
    pt, t = opened(cfg(**ARM), entry=0.25)
    tk(pt, 2, round(lvl(0.25, 0.25) - 0.01, 3))
    assert not t.trailing
    tk(pt, 3, lvl(0.25, 0.25))
    assert t.trailing


def test_unreachable_policy_tp_does_not_lift_floor_above_reachable_level():
    # entry 0.78: the policy's +40% TP bid would be capped at 0.99; the floor lift uses the headroom cap instead
    pt, t = opened(cfg(**ARM), entry=0.78)
    for i, b in enumerate((0.85, 0.90)):
        tk(pt, 2 + i, b)
    assert t.trail_floor_bid < 0.95 and t.status == "open"
