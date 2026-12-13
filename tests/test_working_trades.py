"""Working positions: soft exits (reversal_decay / orderflow_flip) are suppressed once btc_target was reached or the bid is net
profitable; breakeven stop after target; one-time max-hold extension; the flags restore the old behaviour."""

import pytest

from backend.core.config import Settings
from backend.core.models import ExitAlert
from backend.opportunity_scanner.exits import check_exits
from backend.paper_trading.replay import parse_override
from backend.paper_trading.simulator import PaperTrader
from backend.pricing.execution import take_profit_bid
from backend.pricing.fees import kalshi_fee, make_fee_fn
from tests import test_paper_policies as pp
from tests import test_scanner_core as sc

T0 = pp.T0
ENTRY = 0.25
S = Settings().merged({"paper": {"execution_delay_ms": 0}})
OLD = S.merged({"exits": {"soft_exits_only_when_not_working": False, "breakeven_stop_after_target": False}})
FEE = make_fee_fn(S.kalshi, 1.0)
ENTRY_FEE_PC = kalshi_fee(ENTRY, 10) / 10


def lvl(pct, qty):
    return take_profit_bid(ENTRY, ENTRY_FEE_PC, qty, pct, FEE)


def opened(settings=S, latched=False):
    pt = PaperTrader(settings)
    sg = pp.sig(ask=ENTRY)
    pt.on_signal(sg, T0)
    pt.on_tick(T0 + 1, pp.book(bid=0.24, ask=ENTRY), pp.mk())
    if latched:
        sg.btc_target_hit_ts = T0 + 2
    return pt, sg


def tick(pt, bid, t):
    pt.on_tick(T0 + t, pp.book(bid=bid, ask=round(bid + 0.01, 3)), pp.mk())


def statuses(pt):
    return {t.policy: (t.status, t.exit_reason) for t in pt.all_trades()}


def alert(pt, reason, t):
    pt.on_exit_alert(ExitAlert("s1", T0 + t, reason, "x"), T0 + t)


@pytest.mark.parametrize("reason", ["reversal_decay", "orderflow_flip"])
def test_soft_exit_suppressed_after_target(reason):
    pt, _ = opened(latched=True)
    tick(pt, 0.30, 2)  # above breakeven, below every TP
    assert all(t.working_latched_ts is not None for t in pt.all_trades())
    alert(pt, reason, 2)
    tick(pt, 0.30, 3)
    assert all(s == ("open", None) for s in statuses(pt).values())
    assert pt.shadow_signals()  # still watched


@pytest.mark.parametrize("reason", ["reversal_decay", "orderflow_flip"])
def test_soft_exit_suppressed_when_net_profitable_without_target(reason):
    pt, _ = opened()
    tick(pt, 0.30, 2)
    assert all(t.working and t.working_latched_ts is None and t.breakeven_stop_bid is None for t in pt.all_trades())
    alert(pt, reason, 2)
    tick(pt, 0.30, 3)
    assert all(s[0] == "open" for s in statuses(pt).values())


@pytest.mark.parametrize("reason", ["reversal_decay", "orderflow_flip"])
def test_soft_exit_still_fires_when_losing(reason):
    pt, _ = opened()
    tick(pt, 0.22, 2)  # net loss, above the hard stop
    assert not any(t.working for t in pt.all_trades())
    alert(pt, reason, 2)
    tick(pt, 0.22, 3)
    assert all(s == ("closed", reason) for s in statuses(pt).values())


def test_breakeven_level_uses_order_fee_rounding_on_remaining_qty():
    pt, _ = opened(latched=True)
    tick(pt, 0.30, 2)
    ts = {t.policy: t for t in pt.all_trades()}
    be10 = lvl(0.0, 10)
    assert ts["full40"].breakeven_stop_bid == pytest.approx(be10)
    cost = ENTRY + ENTRY_FEE_PC
    assert be10 - cost - FEE(be10, 10) / 10 >= -1e-9
    prev = round(be10 - 0.01, 3)  # 1c tick grid in this range
    assert prev - cost - FEE(prev, 10) / 10 < 0
    # after the trim only 5 contracts remain: its own (per-order rounded) breakeven
    tick(pt, lvl(0.40, 5), 3)
    tick(pt, 0.30, 4)
    run = ts["trim40_run80"]
    assert run.status == "open" and run.breakeven_stop_bid == pytest.approx(lvl(0.0, 5))
    assert ts["full40"].status in ("open", "closed")


def test_breakeven_stop_fires_after_target_and_only_after():
    pt, sg = opened()
    be = lvl(0.0, 10)
    tick(pt, be, 2)  # no target yet: sitting at breakeven is not a stop
    assert all(t.status == "open" for t in pt.all_trades() if t.policy == "full40")
    sg.btc_target_hit_ts = T0 + 3
    tick(pt, 0.30, 3)
    assert all(t.working_latched_ts is not None for t in pt.all_trades())
    tick(pt, round(be + 0.01, 3), 4)
    assert all(t.status == "open" for t in pt.all_trades())
    tick(pt, be, 5)
    for t in pt.all_trades():
        assert t.status == "closed" and t.exit_reason == "breakeven_stop"
        assert t.pnl is not None and t.pnl >= -0.05  # sold flat (net of fees, a tick of slack for the walk)


def test_trim_runner_breakeven_is_the_tighter_stop():
    pt, _ = opened(latched=True)
    tick(pt, lvl(0.40, 5), 2)  # trim leg sells
    run = {t.policy: t for t in pt.all_trades()}["trim40_run80"]
    tick(pt, 0.30, 3)
    assert run.stop_loss_bid < run.breakeven_stop_bid
    tick(pt, run.breakeven_stop_bid, 4)
    assert run.status == "closed" and run.exit_reason == "breakeven_stop" and len(run.exits) == 2


def test_flags_off_restore_old_behaviour():
    pt, _ = opened(OLD, latched=True)
    tick(pt, 0.30, 2)
    assert all(t.working_latched_ts is None and not t.working and t.breakeven_stop_bid is None for t in pt.all_trades())
    alert(pt, "reversal_decay", 2)
    tick(pt, 0.30, 3)
    assert all(s == ("closed", "reversal_decay") for s in statuses(pt).values())
    # no breakeven stop either
    pt2, _ = opened(OLD, latched=True)
    tick(pt2, 0.30, 2)
    tick(pt2, lvl(0.0, 10), 3)
    assert all(t.status == "open" for t in pt2.all_trades() if t.policy == "full40")


def test_replay_set_flags_parse_to_the_old_settings():
    ov = {}
    for s in ("exits.soft_exits_only_when_not_working=false", "exits.breakeven_stop_after_target=false"):
        ov = {"exits": {**ov.get("exits", {}), **parse_override(s)["exits"]}}
    st = Settings().merged(ov)
    assert st.exits.soft_exits_only_when_not_working is False and st.exits.breakeven_stop_after_target is False


# ----------------------------------------------------------------- scanner side
def _chk(sig, bid, now, an=None, st=S):
    from backend.core.models import ContractQuote
    q = ContractQuote("UP", now, bid, bid + 0.02, spread=0.02)
    return check_exits(sig, now, an or sc.analysis(ts=now), None, q, sc.market(), st, True)


def _weak(now):
    a = sc.analysis(ts=now, bull=10.0)  # reversal score collapsed
    return a


def test_scanner_reversal_decay_suppressed_when_target_hit_but_fires_when_losing():
    sig = sc.make_signal(entry_ask=0.25, quantity=10.0, btc_target=50030.0)
    a = _chk(sig, 0.22, T0 + 20, _weak(T0 + 20))
    assert a is not None and a.reason == "reversal_decay"
    sig2 = sc.make_signal(entry_ask=0.25, quantity=10.0, btc_target=50030.0)
    hit = sc.analysis(price=50031.0, ts=T0 + 20, bull=10.0)
    r = _chk(sig2, 0.22, T0 + 20, hit)
    assert sig2.btc_target_hit_ts == T0 + 20 and (r is None or r.reason != "reversal_decay")
    # latch: price falls back below target, still suppressed
    assert _chk(sig2, 0.22, T0 + 25, _weak(T0 + 25)) is None
    assert _chk(sc.make_signal(entry_ask=0.25, quantity=10.0), 0.30, T0 + 20, _weak(T0 + 20)) is None  # net profitable


def test_max_hold_extended_once_while_working():
    sig = sc.make_signal(entry_ask=0.25, quantity=10.0)
    sig.btc_target_hit_ts = T0 + 10
    assert _chk(sig, 0.30, T0 + 120) is None and sig.max_hold_s == 300.0 and sig.max_hold_extended
    assert _chk(sig, 0.30, T0 + 299) is None
    a = _chk(sig, 0.30, T0 + 300)
    assert a is not None and a.reason == "max_hold" and sig.max_hold_s == 300.0  # not extended twice
    plain = sc.make_signal(entry_ask=0.25, quantity=10.0)
    assert _chk(plain, 0.22, T0 + 120).reason == "max_hold"
    old = sc.make_signal(entry_ask=0.25, quantity=10.0)
    old.btc_target_hit_ts = T0 + 10
    assert _chk(old, 0.30, T0 + 120, st=OLD).reason == "max_hold"
