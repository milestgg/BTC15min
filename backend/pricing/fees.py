"""Kalshi fee model: fee = coef * C * P * (1 - P) * multiplier, rounded up to the next cent per order."""

from __future__ import annotations

import math
from typing import Callable

_EPS = 1e-9


def kalshi_fee(
    price: float,
    contracts: float,
    coefficient: float = 0.07,
    multiplier: float = 1.0,
    rounding: str = "cent",
) -> float:
    """Dollar fee for one order of `contracts` at `price` (dollars).

    rounding="cent": ceil to the next $0.01 (epsilon guards float artifacts: 0.07*10*.5*.5=0.175 -> 0.18).
    rounding="none": raw value.
    """
    if contracts <= 0 or price <= 0 or price >= 1:
        return 0.0
    raw = coefficient * contracts * price * (1.0 - price) * multiplier
    if rounding == "none":
        return raw
    return math.ceil(raw * 100.0 - _EPS) / 100.0


def fee_per_contract(price: float, contracts: float, **kw) -> float:
    """Order fee divided by contract count (the cent rounding is amortised over the order)."""
    if contracts <= 0:
        return 0.0
    return kalshi_fee(price, contracts, **kw) / contracts


def make_fee_fn(kalshi_cfg, multiplier: float | None = None) -> Callable[[float, float], float]:
    """fee_fn(price, qty) -> $ using taker/maker coefficient + rounding from KalshiCfg."""
    coef = kalshi_cfg.fee_taker_coefficient if kalshi_cfg.assume_taker else kalshi_cfg.fee_maker_coefficient
    mult = 1.0 if multiplier is None else multiplier

    def fee_fn(price: float, qty: float) -> float:
        return kalshi_fee(price, qty, coef, mult, kalshi_cfg.fee_rounding)

    return fee_fn
