"""Optional orderflow_flip refinements (exits.orderflow_flip_enabled / _persist_s / _min_loss_pct) and paper.exit_delay_ms.
Defaults must keep the original behaviour exactly."""

import pytest

from backend.core.config import Settings
from backend.core.models import ExitAlert, OrderFlowState
from backend.opportunity_scanner.exits import check_exits
from backend.paper_trading.simulator import PaperTrader
from tests import test_paper_policies as pp
from tests import test_scanner_core as sc

T0 = sc.T0
FLIP = OrderFlowState(obi=-0.5, cvd_slope=-3.0)


def flip_check(settings, sig, now, bid=0.25, flip=True):
    an = sc.analysis(ts=now)
    if flip:
        an.orderflow = FLIP
    return check_exits(sig, now, an, None, sc._q(bid), sc.market(), settings, True)


def test_defaults_keep_current_behaviour():
    ex = Settings().exits
    assert ex.orderflow_flip_enabled is True and ex.orderflow_flip_persist_s == 0.0 and ex.orderflow_flip_min_loss_pct == 0.0
    assert Settings().paper.exit_delay_ms is None
    sig = sc.make_signal()
    a = flip_check(Settings(), sig, T0 + 20)
    assert a is not None and a.reason == "orderflow_flip" and sig.of_flip_since is None


def test_disabled_never_fires():
    s = Settings().merged({"exits": {"orderflow_flip_enabled": False}})
    assert flip_check(s, sc.make_signal(), T0 + 20) is None


def test_persistence_needs_continuous_flip():
    s = Settings().merged({"exits": {"orderflow_flip_persist_s": 5.0}})
    sig = sc.make_signal()
    assert flip_check(s, sig, T0 + 20) is None and sig.of_flip_since == T0 + 20
    assert flip_check(s, sig, T0 + 24) is None
    assert flip_check(s, sig, T0 + 25).reason == "orderflow_flip"
    # a break in the flip resets the timer
    sig2 = sc.make_signal()
    assert flip_check(s, sig2, T0 + 20) is None
    assert flip_check(s, sig2, T0 + 23, flip=False) is None and sig2.of_flip_since is None
    assert flip_check(s, sig2, T0 + 26) is None  # timer restarted at 26
    assert flip_check(s, sig2, T0 + 31).reason == "orderflow_flip"


def opened(settings):
    pt = PaperTrader(settings)
    pt.on_signal(pp.sig(ask=0.25), pp.T0)
    pt.on_tick(pp.T0 + 1, pp.book(bid=0.24, ask=0.25), pp.mk())
    return pt


def tick_alert(pt, bid, t):
    pt.on_tick(pp.T0 + t, pp.book(bid=bid, ask=round(bid + 0.01, 3)), pp.mk())
    pt.on_exit_alert(ExitAlert("s1", pp.T0 + t, "orderflow_flip", "x"), pp.T0 + t)
    pt.on_tick(pp.T0 + t + 1, pp.book(bid=bid, ask=round(bid + 0.01, 3)), pp.mk())


BASE = {"paper": {"execution_delay_ms": 0}}


def test_min_loss_blocks_small_loss_allows_big_loss():
    s = Settings().merged({**BASE, "exits": {"orderflow_flip_min_loss_pct": 0.20}})
    pt = opened(s)
    tick_alert(pt, 0.23, 2)  # about -12% net: not enough
    assert all(t.status == "open" for t in pt.all_trades()) and pt.shadow_signals()
    tick_alert(pt, 0.19, 4)  # about -30% net (above the -50% hard stop): exits
    assert all(t.status == "closed" and t.exit_reason == "orderflow_flip" for t in pt.all_trades())


def test_min_loss_default_off_exits_on_small_loss():
    pt = opened(Settings().merged(BASE))
    tick_alert(pt, 0.23, 2)
    assert all(t.status == "closed" and t.exit_reason == "orderflow_flip" for t in pt.all_trades())


def test_exit_delay_separate_from_entry_delay():
    s = Settings().merged({"paper": {"execution_delay_ms": 0, "exit_delay_ms": 5000}})
    pt = opened(s)
    assert all(t.status == "open" for t in pt.all_trades())  # entry filled with no delay
    pt.on_exit_alert(ExitAlert("s1", pp.T0 + 2, "invalidation", "x"), pp.T0 + 2)
    pt.on_tick(pp.T0 + 4, pp.book(bid=0.22, ask=0.23), pp.mk())
    assert all(t.status == "open" for t in pt.all_trades())  # 5 s exit delay not yet elapsed
    pt.on_tick(pp.T0 + 8, pp.book(bid=0.22, ask=0.23), pp.mk())
    assert all(t.status == "closed" and t.exit_reason == "invalidation" for t in pt.all_trades())
