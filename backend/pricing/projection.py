"""Contract projection: value of UP/DOWN if BTC reaches a target after horizon h.

Price conventions: `ref_price` is in reference (BRTI-equivalent) space. Prices passed as targets,
invalidations, grid prices and `btc_price` are PROXY (Coinbase) prices as seen on the chart; they are
converted with `+ basis` when cfg.pricing.basis_enabled.

Path assumption: from ref now to the target at now + h linearly; samples that fall inside the averaging
window (integer seconds >= close-59) on that path enter the settlement average, afterwards the price is
held at the target. Time decay is included (tau' = tau - h).

Theoretical value = model probability. Executable (conservative) exit bid =
  theoretical - max(current half-spread, min_exit_half_spread) - exit_slippage_ticks * tick, clamped to [0, 1].
"""

from __future__ import annotations

import math
from typing import Optional, Sequence

from backend.core.config import Settings
from backend.core.models import ContractQuote, Direction, Projection, ProjectionPoint
from backend.pricing.execution import tick_size
from backend.pricing.fair_value import extra_sd_for, p_up_at, pad_observed, prob_up, settlement_distribution


def _basis(cfg: Settings, basis: float) -> float:
    return basis if cfg.pricing.basis_enabled else 0.0


def path_p_up(
    ref_price: float,
    target_ref: float,
    horizon_s: float,
    strike: float,
    now: float,
    close_ts: float,
    sigma_log: float,
    observed: Sequence[float],
    extra_sd: float,
    window_s: int = 60,
    vol_mult: float = 1.0,
) -> tuple[float, float, float]:
    """(p_up, mean, sd) at now + h assuming a linear path ref -> target over h, then flat at target."""
    now2 = now + horizon_s
    tau_now = close_ts - now
    obs = pad_observed(observed, ref_price, tau_now, window_s) if tau_now <= window_s else []
    first_grid = int(math.ceil(close_ts)) - window_s + 1
    t0 = max(int(math.floor(now)) + 1, first_grid)
    for t in range(t0, int(math.floor(now2)) + 1):
        if t > math.ceil(close_ts):
            break
        frac = 1.0 if horizon_s <= 0 else min(1.0, max(0.0, (t - now) / horizon_s))
        obs.append(ref_price + (target_ref - ref_price) * frac)
    mean, sd = settlement_distribution(
        target_ref, now2, close_ts, target_ref * sigma_log * vol_mult, obs, window_s, extra_sd
    )
    return prob_up(mean, sd, strike), mean, sd


def exit_bid(theoretical: float, half_spread: float, cfg: Settings, price_ranges=None) -> float:
    """Conservative executable exit bid from a theoretical contract value."""
    hs = max(half_spread, cfg.projection.min_exit_half_spread)
    tick = tick_size(min(max(theoretical, 0.0), 1.0), price_ranges)
    return min(1.0, max(0.0, theoretical - hs - cfg.projection.exit_slippage_ticks * tick))


def _half_spread(quote: Optional[ContractQuote]) -> float:
    if quote is not None and quote.spread is not None:
        return quote.spread / 2.0
    return 0.0


def project_contract(
    direction: Direction,
    ref_price: float,
    strike: float,
    now: float,
    close_ts: float,
    sigma_per_sec_log: float,
    observed: Sequence[float],
    target: Optional[float],
    target_source: str,
    invalidation: Optional[float],
    quote: ContractQuote,
    cfg: Settings,
    basis: float,
    basis_known: bool,
    window_s: int = 60,
    price_ranges=None,
) -> Projection:
    """Project the contract to the BTC `target` at each cfg.projection.horizons_s (skipping h > tau).

    If target is None, points show pure time decay at the current price. The invalidation value/bid is
    evaluated at the invalidation price after min(invalidation_horizon_s, tau) seconds."""
    b = _basis(cfg, basis)
    extra = extra_sd_for(cfg.pricing, basis_known)
    tau = max(0.0, close_ts - now)
    hs = _half_spread(quote)
    tgt_ref = ref_price if target is None else target + b
    points: list[ProjectionPoint] = []
    for h in cfg.projection.horizons_s:
        if h > tau:
            continue
        p, _, _ = path_p_up(ref_price, tgt_ref, h, strike, now, close_ts, sigma_per_sec_log, observed, extra, window_s)
        points.append(
            ProjectionPoint(
                horizon_s=int(h),
                btc_price=ref_price - b if target is None else target,
                tau_s=tau - h,
                fair_value_up=p,
                fair_value_down=1.0 - p,
                exit_bid_up=exit_bid(p, hs, cfg, price_ranges),
                exit_bid_down=exit_bid(1.0 - p, hs, cfg, price_ranges),
            )
        )
    inv_val: Optional[float] = None
    inv_bid: Optional[float] = None
    if invalidation is not None:
        h = min(float(cfg.projection.invalidation_horizon_s), tau)
        p, _, _ = path_p_up(ref_price, invalidation + b, h, strike, now, close_ts, sigma_per_sec_log, observed, extra, window_s)
        inv_val = p if direction == "UP" else 1.0 - p
        inv_bid = exit_bid(inv_val, hs, cfg, price_ranges)
    return Projection(
        direction=direction,
        btc_target=target,
        target_source=target_source,
        btc_invalidation=invalidation,
        points=points,
        invalidation_value=inv_val,
        invalidation_bid=inv_bid,
    )


def scenario_value(
    btc_price: float,
    horizon_s: float,
    ref_price: float,
    strike: float,
    now: float,
    close_ts: float,
    sigma_per_sec_log: float,
    observed: Sequence[float],
    cfg: Settings,
    basis: float,
    basis_known: bool,
    window_s: int = 60,
) -> dict:
    """Theoretical UP/DOWN value if BTC (proxy price) is `btc_price` after `horizon_s` (linear path)."""
    b = _basis(cfg, basis)
    extra = extra_sd_for(cfg.pricing, basis_known)
    tau = max(0.0, close_ts - now)
    h = min(max(0.0, float(horizon_s)), tau)
    tgt = btc_price + b
    p, mean, sd = path_p_up(ref_price, tgt, h, strike, now, close_ts, sigma_per_sec_log, observed, extra, window_s)
    ps = [
        path_p_up(ref_price, tgt, h, strike, now, close_ts, sigma_per_sec_log, observed, extra, window_s, m)[0]
        for m in cfg.pricing.vol_multipliers
    ]
    return {
        "btc_price": btc_price,
        "horizon_s": horizon_s,
        "tau_after_s": tau - h,
        "up_value": p,
        "down_value": 1.0 - p,
        "up_low": min(ps + [p]),
        "up_high": max(ps + [p]),
        "mean": mean,
        "sd": sd,
    }


def scenario_grid(
    ref_price: float,
    strike: float,
    now: float,
    close_ts: float,
    sigma_per_sec_log: float,
    observed: Sequence[float],
    prices: list[float],
    horizons: list[int],
    cfg: Settings,
    basis: float,
    basis_known: bool,
    window_s: int = 60,
) -> dict:
    """{"prices", "horizons", "up", "down"}; up[i][j] = theoretical UP value at prices[i] after horizons[j]."""
    up: list[list[float]] = []
    down: list[list[float]] = []
    for pr in prices:
        ru, rd = [], []
        for h in horizons:
            v = scenario_value(pr, h, ref_price, strike, now, close_ts, sigma_per_sec_log, observed, cfg, basis, basis_known, window_s)
            ru.append(v["up_value"])
            rd.append(v["down_value"])
        up.append(ru)
        down.append(rd)
    return {"prices": list(prices), "horizons": list(horizons), "up": up, "down": down}
