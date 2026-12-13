import math

import numpy as np
import pytest

from backend.core.config import PricingCfg, Settings
from backend.core.models import KalshiBook, KalshiMarket
from backend.pricing.execution import contract_quote, tick_size, walk_book
from backend.pricing.fair_value import compute_fair_value, prob_up, settlement_distribution
from backend.pricing.fees import kalshi_fee, make_fee_fn
from backend.pricing.reference import settlement_from_prints, window_observed
from backend.pricing.volatility import SECONDS_PER_YEAR, EwmaVolEstimator


# ------------------------------------------------------------------ fees
@pytest.mark.parametrize(
    "p,c,exp",
    [(0.5, 10, 0.18), (0.24, 10, 0.13), (0.5, 1, 0.02), (0.5, 100, 1.75), (0.99, 1, 0.01)],
)
def test_fee_cent_rounding(p, c, exp):
    assert kalshi_fee(p, c) == pytest.approx(exp)


def test_fee_none_and_multiplier():
    assert kalshi_fee(0.5, 10, rounding="none") == pytest.approx(0.175)
    assert kalshi_fee(0.5, 10, multiplier=2.0, rounding="none") == pytest.approx(0.35)
    assert kalshi_fee(0.5, 10, coefficient=0.0175) == pytest.approx(0.05)  # 0.04375 -> 0.05
    assert kalshi_fee(0.0, 10) == 0.0 and kalshi_fee(0.5, 0) == 0.0


def test_make_fee_fn():
    s = Settings()
    assert make_fee_fn(s.kalshi)(0.5, 10) == pytest.approx(0.18)


# ------------------------------------------------------------------ settlement variance vs Monte Carlo
def _mc_avg(ref, tau, sigma, observed, n=60, trials=200000, seed=1):
    rng = np.random.default_rng(seed)
    if tau > n:
        g = int(round(tau - n))
        # sample times g+1..g+n
        steps = rng.normal(0, sigma, size=(trials, g + n))
        path = ref + np.cumsum(steps, axis=1)
        return path[:, g:].mean(axis=1)
    k = int(math.ceil(tau))
    steps = rng.normal(0, sigma, size=(trials, k))
    path = ref + np.cumsum(steps, axis=1)
    return (sum(observed) + path.sum(axis=1)) / n


def test_variance_before_window_matches_mc():
    ref, sigma = 50000.0, 5.0
    mean, sd = settlement_distribution(ref, 0.0, 480.0, sigma, [])
    a = _mc_avg(ref, 480.0, sigma, [])
    assert mean == ref
    assert sd == pytest.approx(a.std(), rel=0.02)
    assert a.mean() == pytest.approx(ref, abs=0.5)


def test_variance_inside_window_matches_mc():
    ref, sigma = 50000.0, 5.0
    obs = [50010.0] * 35  # 25 remaining -> tau = 25
    mean, sd = settlement_distribution(ref, 100.0, 125.0, sigma, obs)
    a = _mc_avg(ref, 25.0, sigma, obs)
    assert mean == pytest.approx((sum(obs) + 25 * ref) / 60)
    assert mean == pytest.approx(a.mean(), abs=0.5)
    assert sd == pytest.approx(a.std(), rel=0.02)


def test_exact_formulas_and_continuity_at_window_edge():
    n, s = 60, 3.0
    _, sd_at = settlement_distribution(100.0, 0.0, 60.0, s, [])
    assert sd_at ** 2 == pytest.approx(s ** 2 * (n + 1) * (2 * n + 1) / (6 * n))
    _, sd_just = settlement_distribution(100.0, 0.0, 60.0001, s, [])
    assert sd_just == pytest.approx(sd_at, rel=1e-3)
    # extra_sd inside window scales with k/n
    _, sd = settlement_distribution(100.0, 0.0, 30.0, 0.0, [100.0] * 30, extra_sd=10.0)
    assert sd == pytest.approx(5.0)


def test_degenerate_after_close():
    mean, sd = settlement_distribution(100.0, 10.0, 10.0, 5.0, [101.0] * 60)
    assert sd == 0.0 and mean == pytest.approx(101.0)
    assert prob_up(mean, sd, 101.0) == 1.0  # tie counts as UP
    assert prob_up(mean, sd, 101.01) == 0.0


# ------------------------------------------------------------------ prob / fair value
CFG = PricingCfg()


def fv(ref, strike=50000.0, now=0.0, close=480.0, sig=1e-4, obs=(), basis=0.0, known=True):
    return compute_fair_value(ref, strike, now, close, sig, list(obs), CFG, basis, known)


def test_prob_symmetry_at_strike():
    f = fv(50000.0)
    assert f.p_up == pytest.approx(0.5)
    assert f.down_value == pytest.approx(0.5)
    assert f.p_up_low <= f.p_up <= f.p_up_high


def test_monotonic_in_price():
    ps = [fv(r).p_up for r in range(49800, 50201, 50)]
    assert ps == sorted(ps)
    assert fv(50100).delta_up_per_100 > 0


def test_tau_to_zero_goes_to_step():
    # above strike: p -> 1; below: p -> 0, monotone as tau shrinks
    up = [fv(50030.0, now=480 - t, close=480.0, obs=[50030.0] * int(max(0, 60 - t))).p_up for t in (120, 60, 30, 5, 0.0)]
    dn = [fv(49970.0, now=480 - t, close=480.0, obs=[49970.0] * int(max(0, 60 - t))).p_up for t in (120, 60, 30, 5, 0.0)]
    assert up == sorted(up) and up[-1] == 1.0
    assert dn == sorted(dn, reverse=True) and dn[-1] == 0.0


def test_observed_samples_dominate():
    obs = [50080.0] * 59
    f = fv(50000.0, now=479.5, close=480.0, obs=obs)
    assert f.in_averaging_window and f.observed_samples == 59
    assert f.p_up > 0.999
    f2 = fv(50000.0, now=479.5, close=480.0, obs=[49920.0] * 59)
    assert f2.p_up < 0.001


def test_basis_known_vs_unknown_widens():
    a = fv(50050.0, known=True)
    b = fv(50050.0, known=False)
    assert b.sd_settlement > a.sd_settlement
    assert b.p_up < a.p_up  # above strike -> more uncertainty pulls toward 0.5
    assert b.basis_known is False


def test_theta_decay_toward_extremes():
    f = fv(50060.0, now=0.0, close=300.0)
    assert f.theta_up_per_min > 0  # above strike, time passing raises P(UP)
    g = fv(49940.0, now=0.0, close=300.0)
    assert g.theta_up_per_min < 0


def test_sanity_scenario_prints(capsys):
    for ann in (0.35, 0.5, 0.8):
        sig = ann / math.sqrt(SECONDS_PER_YEAR)
        f = compute_fair_value(49920.0, 50000.0, 0.0, 480.0, sig, [], CFG, 0.0, True)
        print(f"annual vol {ann:.2f}: p_up={f.p_up:.3f} band=({f.p_up_low:.3f},{f.p_up_high:.3f}) sd={f.sd_settlement:.1f}")
        assert 0.0 < f.p_up < 0.5


# ------------------------------------------------------------------ vol
def test_ewma_recovers_gbm_sigma():
    rng = np.random.default_rng(7)
    sig = 1e-4
    est = EwmaVolEstimator(300.0, 0.05, 3.0)
    p = 50000.0
    assert est.sigma_per_sec() is None
    for t in range(6000):
        p *= math.exp(rng.normal(0, sig))
        est.update(float(t), p)
        if t == 10:
            assert est.sigma_per_sec() is None  # warm-up
    assert est.sigma_per_sec() == pytest.approx(sig, rel=0.25)
    assert est.annualized() == pytest.approx(sig * math.sqrt(SECONDS_PER_YEAR), rel=0.25)


def test_ewma_gap_scaling_and_defaults():
    rng = np.random.default_rng(3)
    sig = 1e-4
    est = EwmaVolEstimator(300.0, 0.05, 3.0)
    p, t = 50000.0, 0.0
    for _ in range(4000):
        dt = float(rng.choice([1, 1, 1, 5]))
        t += dt
        p *= math.exp(rng.normal(0, sig * math.sqrt(dt)))
        est.update(t, p)
    assert est.sigma_per_sec() == pytest.approx(sig, rel=0.25)
    cold = EwmaVolEstimator(300.0, 0.15, 3.0)
    assert cold.sigma_or_default(0.6) == pytest.approx(0.6 / math.sqrt(SECONDS_PER_YEAR))
    assert cold.sigma_or_default() == pytest.approx(0.15 / math.sqrt(SECONDS_PER_YEAR))


def test_ewma_floor_cap():
    est = EwmaVolEstimator(10.0, 0.5, 1.0, min_samples=5)
    for t in range(100):
        est.update(float(t), 100.0)  # zero vol
    assert est.annualized() == pytest.approx(0.5)
    est2 = EwmaVolEstimator(10.0, 0.5, 1.0, min_samples=5)
    p = 100.0
    for t in range(100):
        p *= 1.01 if t % 2 else 0.99
        est2.update(float(t), p)
    assert est2.annualized() == pytest.approx(1.0)


# ------------------------------------------------------------------ reference
def mkt(open_ts=1000.0, strike=50000.0, close=None):
    return KalshiMarket(
        ticker="T", event_ticker="E", series_ticker="S", title="t", open_ts=open_ts,
        close_ts=close or open_ts + 900, expected_expiration_ts=None, strike=strike,
        strike_type="greater_or_equal", status="active",
    )


def test_window_observed_uses_official_prints_only():
    m = mkt(open_ts=0.0, close=900.0)
    spot = {t: float(t) for t in range(835, 870) if t != 850}
    obs = window_observed(m, 869.5, spot)  # window seconds 841..869 observed
    assert len(obs.values) == 29 and obs.n_official == 28 and obs.n_expected == 29
    assert obs.values[0] == 841.0 and obs.values[9] == 850.0 - 1.0 and obs.values[10] == 851.0  # second 850 forward-filled
    assert obs.coverage == pytest.approx(28 / 29)
    assert window_observed(m, 800.0, spot).values == []
    assert window_observed(m, 800.0, spot).coverage is None


def test_settlement_from_prints_is_the_60_second_average():
    m = mkt(open_ts=0.0, close=900.0)
    spot = {t: 50000.0 + t for t in range(700, 900)}
    # offset 1 s: window = seconds 840..899
    assert settlement_from_prints(m, spot, 1.0) == pytest.approx(sum(50000.0 + t for t in range(840, 900)) / 60.0)
    # too few prints -> no value (the engine then falls back to Kalshi's own settlement number)
    assert settlement_from_prints(m, {t: 1.0 for t in range(880, 900)}, 1.0) is None


# ------------------------------------------------------------------ execution
def test_tick_size():
    assert tick_size(0.05, None) == 0.001
    assert tick_size(0.5, None) == 0.01
    assert tick_size(0.95, None) == 0.001
    assert tick_size(0.10, None) == 0.01 and tick_size(0.90, None) == 0.01
    rngs = [{"start": "0.0000", "end": "0.0200", "step": "0.0010"}, {"start": "0.0200", "end": "0.9800", "step": "0.0100"}, {"start": "0.9800", "end": "1.0000", "step": "0.0010"}]
    assert tick_size(0.015, rngs) == 0.001
    assert tick_size(0.05, rngs) == 0.01
    assert tick_size(0.02, rngs) == 0.01  # boundary -> coarser
    assert tick_size(0.99, rngs) == 0.001


def _book():
    return KalshiBook("T", 0.0, yes_bids=[(0.20, 30), (0.19, 50), (0.10, 100)], no_bids=[(0.76, 5), (0.75, 20), (0.74, 40), (0.50, 10)])


def test_contract_quote_from_book():
    b = _book()
    q = contract_quote(b, "UP", 2, 1.0)
    assert q.bid == 0.20 and q.ask == pytest.approx(0.24)  # 1 - best NO bid
    assert q.spread == pytest.approx(0.04)
    assert q.ask_size == 5 and q.ask_depth == 5 + 20 + 40  # within 2 ticks (0.24..0.26)
    assert q.bid_depth == 80
    d = contract_quote(b, "DOWN", 2, 1.0)
    assert d.bid == 0.76 and d.ask == pytest.approx(0.80)
    assert contract_quote(None, "UP", 2, 1.0).ask is None
    assert contract_quote(KalshiBook("T", 0, [], []), "UP", 2, 1.0).bid is None


def test_walk_book_buy_sell_partial():
    fee_fn = lambda p, q: 0.01 * q
    e = walk_book([(0.26, 40), (0.24, 5), (0.25, 20)], 10, "buy", "UP", fee_fn)
    assert e.fully_filled and e.filled_qty == 10
    assert e.avg_price == pytest.approx((5 * 0.24 + 5 * 0.25) / 10)
    assert e.worst_price == 0.25 and e.fee == pytest.approx(0.10)
    p = walk_book([(0.20, 4), (0.19, 3)], 10, "sell", "UP", fee_fn)
    assert not p.fully_filled and p.filled_qty == 7 and p.worst_price == 0.19
    assert p.avg_price == pytest.approx((4 * 0.20 + 3 * 0.19) / 7)
    z = walk_book([], 10, "buy", "UP", fee_fn)
    assert z.filled_qty == 0 and z.avg_price is None and z.fee == 0.0
