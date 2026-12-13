"""Settlement distribution and fair value of the KXBTC15M UP (YES) contract.

Model: the reference price follows arithmetic Brownian motion with absolute vol
sigma_abs = ref * sigma_log per sqrt(second). Settlement value A is the simple average of n = 60
one-second samples at times close-59 .. close (so the last sample is at tau = 0).

Derivation (Delta = 1 s, W standard BM, Cov(W_s, W_t) = sigma^2 min(s,t)):

Before the window (tau > n): samples are at offsets t_i = g + i from now, g = tau - n, i = 1..n.
  Var(A) = (sigma^2 / n^2) * sum_{i,j} min(g+i, g+j) = sigma^2 [ g + (1/n^2) sum_{i,j} min(i,j) ]
  and sum_{i,j<=n} min(i,j) = n(n+1)(2n+1)/6, hence
  Var(A) = sigma^2 [ g + Delta (n+1)(2n+1) / (6n) ],   E[A] = ref.

Inside the window: m samples are observed (sum S_obs), k = n - m remain at offsets 1..k:
  A = (S_obs + sum_{i<=k} (ref + W_i)) / n
  E[A]   = (S_obs + k ref) / n
  Var(A) = sigma^2 Delta k(k+1)(2k+1) / (6 n^2)
After close (k = 0) A is the observed average (degenerate).

`extra_sd` is basis uncertainty (USD): added in quadrature before the window, and scaled by k/n inside
(per the contract in docs/ARCHITECTURE.md section 3.4). NOTE: the observed samples carry the same basis
error, so scaling by k/n is slightly optimistic once most samples are observed.

P(UP) = P(A >= K) = 1 - Phi((K - E[A]) / sd); ties count as UP (sd -> 0 gives a step function).
No technical-indicator adjustments are ever applied to the probability.
"""

from __future__ import annotations

import math
from typing import Sequence

from backend.core.config import PricingCfg
from backend.core.models import FairValue


def _k_and_sum(tau: float, observed: Sequence[float], n: int, ref: float) -> tuple[int, float]:
    """Number of remaining samples k and the sum of the n-k observed samples.

    k comes from time (ceil(tau)); if fewer samples than expected were supplied (feed gaps) the missing
    ones are imputed with the mean of the supplied samples (or ref if none); extras are truncated
    (keeping the most recent)."""
    k = 0 if tau <= 0 else min(n, int(math.ceil(tau - 1e-9)))
    m_exp = n - k
    obs = list(observed)
    if m_exp <= 0:
        return k, 0.0
    if len(obs) > m_exp:
        obs = obs[-m_exp:]
    s = float(sum(obs))
    missing = m_exp - len(obs)
    if missing > 0:
        fill = (s / len(obs)) if obs else ref
        s += missing * fill
    return k, s


def settlement_distribution(
    ref_price: float,
    now: float,
    close_ts: float,
    sigma_abs_per_sec: float,
    observed: Sequence[float],
    window_s: int = 60,
    extra_sd: float = 0.0,
) -> tuple[float, float]:
    """(mean, sd) of the n-sample settlement average. See module docstring for the derivation."""
    n = int(window_s)
    tau = close_ts - now
    s2 = sigma_abs_per_sec * sigma_abs_per_sec
    if tau > n:
        g = tau - n
        var = s2 * (g + (n + 1) * (2 * n + 1) / (6.0 * n)) + extra_sd * extra_sd
        return ref_price, math.sqrt(var)
    k, s_obs = _k_and_sum(tau, observed, n, ref_price)
    mean = (s_obs + k * ref_price) / n
    var = s2 * k * (k + 1) * (2 * k + 1) / (6.0 * n * n) + (k / n) ** 2 * extra_sd * extra_sd
    return mean, math.sqrt(var)


def prob_up(mean: float, sd: float, strike: float) -> float:
    """P(avg >= strike). sd -> 0 gives a step (>= counts as UP)."""
    if sd <= 1e-9:
        return 1.0 if mean >= strike else 0.0
    z = (mean - strike) / (sd * math.sqrt(2.0))
    return 0.5 * (1.0 + math.erf(z))


def pad_observed(observed: Sequence[float], ref: float, tau: float, n: int) -> list[float]:
    """Pad `observed` up to the count implied by tau (n - ceil(tau)) with `ref` (price unchanged)."""
    k = 0 if tau <= 0 else min(n, int(math.ceil(tau - 1e-9)))
    exp = n - k
    obs = list(observed)
    if len(obs) < exp:
        obs += [ref] * (exp - len(obs))
    return obs


def extra_sd_for(cfg: PricingCfg, basis_known: bool) -> float:
    return cfg.basis_known_sd if basis_known else cfg.basis_unknown_sd


def p_up_at(
    ref_price: float,
    strike: float,
    now: float,
    close_ts: float,
    sigma_log: float,
    observed: Sequence[float],
    extra_sd: float,
    window_s: int = 60,
    vol_mult: float = 1.0,
) -> tuple[float, float, float]:
    mean, sd = settlement_distribution(ref_price, now, close_ts, ref_price * sigma_log * vol_mult, observed, window_s, extra_sd)
    return prob_up(mean, sd, strike), mean, sd


def compute_fair_value(
    ref_price: float,
    strike: float,
    now: float,
    close_ts: float,
    sigma_per_sec_log: float,
    observed: Sequence[float],
    cfg: PricingCfg,
    basis: float,
    basis_known: bool,
    window_s: int = 60,
) -> FairValue:
    """Fair value of UP/DOWN with uncertainty band over cfg.vol_multipliers and finite-difference greeks.

    delta = p(ref + 100) - p(ref); theta = (p(now + dt, price unchanged) - p(now)) scaled to per minute,
    dt = min(60, tau)."""
    extra = extra_sd_for(cfg, basis_known)
    tau = max(0.0, close_ts - now)
    p, mean, sd = p_up_at(ref_price, strike, now, close_ts, sigma_per_sec_log, observed, extra, window_s)
    ps = [p_up_at(ref_price, strike, now, close_ts, sigma_per_sec_log, observed, extra, window_s, m)[0] for m in cfg.vol_multipliers]
    p_low, p_high = min(ps + [p]), max(ps + [p])
    p_up100, _, _ = p_up_at(ref_price + 100.0, strike, now, close_ts, sigma_per_sec_log, observed, extra, window_s)
    delta = p_up100 - p
    dt = min(60.0, tau)
    theta = 0.0
    if dt > 0:
        obs2 = pad_observed(observed, ref_price, tau - dt, window_s)
        p2, _, _ = p_up_at(ref_price, strike, now + dt, close_ts, sigma_per_sec_log, obs2, extra, window_s)
        theta = (p2 - p) / dt * 60.0
    n_obs = max(0, window_s - (0 if tau <= 0 else min(window_s, int(math.ceil(tau - 1e-9))))) if tau <= window_s else 0
    return FairValue(
        ts=now,
        ref_price=ref_price,
        strike=strike,
        tau_s=tau,
        sigma_per_sec=sigma_per_sec_log,
        p_up=p,
        p_up_low=p_low,
        p_up_high=p_high,
        up_value=p,
        down_value=1.0 - p,
        delta_up_per_100=delta,
        theta_up_per_min=theta,
        mean_settlement=mean,
        sd_settlement=sd,
        in_averaging_window=tau <= window_s,
        observed_samples=min(len(observed), n_obs) if tau <= window_s else 0,
        basis=basis,
        basis_known=basis_known,
    )
