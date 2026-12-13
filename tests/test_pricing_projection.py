import math

import pytest

from backend.core.config import Settings
from backend.core.models import KalshiBook
from backend.pricing.execution import contract_quote
from backend.pricing.fair_value import compute_fair_value
from backend.pricing.projection import exit_bid, project_contract, scenario_grid, scenario_value

S = Settings()
SIG = 0.5 / math.sqrt(365 * 86400)
BOOK = KalshiBook("T", 0.0, yes_bids=[(0.22, 50)], no_bids=[(0.76, 30), (0.75, 30)])
Q = contract_quote(BOOK, "UP", 2, 0.0)


def proj(**kw):
    a = dict(direction="UP", ref_price=49960.0, strike=50000.0, now=0.0, close_ts=480.0, sigma_per_sec_log=SIG, observed=[],
             target=50030.0, target_source="zone", invalidation=49925.0, quote=Q, cfg=S, basis=0.0, basis_known=True)
    a.update(kw)
    return project_contract(**a)


def test_points_and_horizons_skipped_beyond_tau():
    p = proj(now=440.0)  # tau = 40 -> only 15, 30
    assert [x.horizon_s for x in p.points] == [15, 30]
    assert [x.horizon_s for x in proj().points] == [15, 30, 60, 120]


def test_target_raises_value_and_down_complements():
    p = proj()
    base = compute_fair_value(49960.0, 50000.0, 0.0, 480.0, SIG, [], S.pricing, 0.0, True).p_up
    for x in p.points:
        assert x.fair_value_up > base
        assert x.fair_value_up + x.fair_value_down == pytest.approx(1.0)
        assert x.tau_s == pytest.approx(480 - x.horizon_s)
    assert p.invalidation_value < base


def test_time_decay_same_price_moves_toward_extremes():
    # price held above the strike: value rises with time; below: falls
    hi = proj(ref_price=50040.0, target=50040.0, now=420.0, close_ts=480.0, observed=[50040.0] * 0)
    lo = proj(ref_price=49960.0, target=49960.0, now=420.0, close_ts=480.0)
    v_hi = [x.fair_value_up for x in hi.points]
    v_lo = [x.fair_value_up for x in lo.points]
    assert v_hi == sorted(v_hi) and v_hi[-1] > v_hi[0]
    assert v_lo == sorted(v_lo, reverse=True) and v_lo[-1] < v_lo[0]


def test_no_target_is_pure_decay():
    p = proj(target=None, target_source="")
    assert p.btc_target is None and all(x.btc_price == 49960.0 for x in p.points)


def test_exit_bid_conservatism():
    # theoretical 0.50, spread 4c -> half 2c, slip 1 tick 0.01 -> 0.47
    assert exit_bid(0.50, 0.02, S) == pytest.approx(0.47)
    # tiny spread uses min_exit_half_spread
    assert exit_bid(0.50, 0.0, S) == pytest.approx(0.48)
    assert exit_bid(0.005, 0.02, S) == 0.0
    assert exit_bid(1.0, 0.0, S) <= 1.0
    for x in proj().points:
        assert x.exit_bid_up < x.fair_value_up and x.exit_bid_down < x.fair_value_down
        assert 0.0 <= x.exit_bid_up <= 1.0


def test_inside_window_path_includes_samples():
    # inside the window, a high target pulls samples up -> larger p than same-time flat price
    flat = proj(now=430.0, ref_price=49990.0, target=49990.0, observed=[49990.0] * 10, invalidation=None)
    up = proj(now=430.0, ref_price=49990.0, target=50040.0, observed=[49990.0] * 10, invalidation=None)
    assert up.points[-1].fair_value_up > flat.points[-1].fair_value_up


def test_basis_applied_to_proxy_targets():
    a = proj(basis=20.0, basis_known=True)
    b = proj(basis=0.0, basis_known=True)
    assert a.points[0].fair_value_up > b.points[0].fair_value_up
    c = proj(basis=20.0, cfg=S.merged({"pricing": {"basis_enabled": False}}))
    assert c.points[0].fair_value_up == pytest.approx(b.points[0].fair_value_up)


def test_scenario_value_and_grid():
    v = scenario_value(50030.0, 60, 49960.0, 50000.0, 0.0, 480.0, SIG, [], S, 0.0, True)
    assert v["tau_after_s"] == 420 and v["up_value"] + v["down_value"] == pytest.approx(1.0)
    assert v["up_low"] <= v["up_value"] <= v["up_high"]
    g = scenario_grid(49960.0, 50000.0, 0.0, 480.0, SIG, [], [49900.0, 49960.0, 50040.0], [15, 60], S, 0.0, True)
    assert len(g["up"]) == 3 and len(g["up"][0]) == 2
    col = [g["up"][i][1] for i in range(3)]
    assert col == sorted(col)
    assert g["up"][2][0] + g["down"][2][0] == pytest.approx(1.0)
    # horizon beyond tau clamps to settlement
    end = scenario_value(50100.0, 9999, 49960.0, 50000.0, 440.0, 480.0, SIG, [50000.0] * 20, S, 0.0, True)
    assert end["tau_after_s"] == 0.0 and end["up_value"] == pytest.approx(1.0)
