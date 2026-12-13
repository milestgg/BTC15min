"""Kalshi quote / order-book execution helpers."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Callable, Optional

from backend.core.models import ContractQuote, Direction, ExecutionEstimate, KalshiBook, PriceLevel

_DEFAULT_RANGES = [(0.0, 0.10, 0.001), (0.10, 0.90, 0.01), (0.90, 1.0, 0.001)]


def tick_size(price: float, price_ranges: Optional[list[dict]] = None) -> float:
    """Tick at `price`. `price_ranges` = Kalshi [{start,end,step}] (strings ok). At a shared boundary the
    coarser step wins. Default (tapered_deci_cent): 0.001 below 0.10 and above 0.90, else 0.01."""
    if price_ranges:
        steps = []
        for r in price_ranges:
            try:
                lo, hi, st = float(r["start"]), float(r["end"]), float(r["step"])
            except (KeyError, TypeError, ValueError):
                continue
            if lo - 1e-12 <= price <= hi + 1e-12 and st > 0:
                steps.append(st)
        if steps:
            return max(steps)
    if price < 0.10 - 1e-12 or price > 0.90 + 1e-12:
        return 0.001
    return 0.01


def contract_quote(
    book: Optional[KalshiBook],
    direction: Direction,
    depth_ticks: int,
    now: float,
    price_ranges: Optional[list[dict]] = None,
) -> ContractQuote:
    """Bid/ask (UP ask = 1 - best NO bid), sizes, spread and depth within `depth_ticks` ticks of the best."""
    if book is None or not book.valid:
        return ContractQuote(direction=direction, ts=now, bid=None, ask=None)
    bids = book.bids(direction)
    asks = book.asks(direction)
    bid = bids[0][0] if bids else None
    ask = asks[0][0] if asks else None
    bid_size = bids[0][1] if bids else 0.0
    ask_size = asks[0][1] if asks else 0.0
    spread = round(ask - bid, 6) if (bid is not None and ask is not None) else None
    ask_depth = 0.0
    if ask is not None:
        lim = ask + depth_ticks * tick_size(ask, price_ranges) + 1e-9
        ask_depth = sum(s for p, s in asks if p <= lim)
    bid_depth = 0.0
    if bid is not None:
        lim = bid - depth_ticks * tick_size(bid, price_ranges) - 1e-9
        bid_depth = sum(s for p, s in bids if p >= lim)
    return ContractQuote(direction, now, bid, ask, bid_size, ask_size, spread, ask_depth, bid_depth)


def walk_book(
    levels: list[PriceLevel],
    qty: float,
    side: str,
    direction: Direction,
    fee_fn: Optional[Callable[[float, float], float]] = None,
) -> ExecutionEstimate:
    """Walk `levels` for `qty` contracts. buy -> `levels` are asks, taken ascending; sell -> bids, descending.
    Fee = fee_fn(avg_price, filled_qty) (0 if no fn). Partial fills reported via filled_qty / fully_filled."""
    ordered = sorted(levels, key=lambda l: l[0], reverse=(side == "sell"))
    remaining = qty
    cost = 0.0
    filled = 0.0
    worst: Optional[float] = None
    for price, size in ordered:
        if remaining <= 1e-12:
            break
        take = min(remaining, size)
        if take <= 0:
            continue
        cost += take * price
        filled += take
        remaining -= take
        worst = price
    avg = cost / filled if filled > 0 else None
    fee = fee_fn(avg, filled) if (fee_fn is not None and avg is not None) else 0.0
    return ExecutionEstimate(
        direction=direction,
        side=side,  # type: ignore[arg-type]
        quantity=qty,
        filled_qty=filled,
        avg_price=avg,
        worst_price=worst,
        fee=fee,
        fully_filled=filled >= qty - 1e-9,
    )


@dataclass(slots=True)
class SizingResult:
    qty: float  # contracts to buy
    cost: float  # sum of ask-walk fills for `qty` (no fee)
    fee: float  # Kalshi entry fee for one `qty`-contract order (cent-rounded)
    budget: Optional[float]
    depth: float  # contracts available within the slippage cap
    budget_limited: bool  # True if more depth was available than the budget allows

    @property
    def total(self) -> float:
        return self.cost + self.fee


def cap_asks(levels: list[PriceLevel], max_slippage: Optional[float]) -> list[PriceLevel]:
    """Ask levels at or below best ask + max_slippage (None = all levels)."""
    ordered = sorted(levels, key=lambda l: l[0])
    if max_slippage is None or not ordered:
        return ordered
    lim = ordered[0][0] + max_slippage + 1e-9
    return [l for l in ordered if l[0] <= lim]


def size_for_budget(
    book_asks: list[PriceLevel],
    budget: float,
    fee_fn: Callable[[float, float], float],
    max_slippage: Optional[float] = None,
    max_qty: int = 100000,
) -> SizingResult:
    """Largest integer N >= 1 with  walk_cost(asks, N) + fee_fn(avg, N) <= budget.

    Walks the ask side ascending, only levels within `max_slippage` of the best ask. The fee is the whole-order,
    cent-rounded Kalshi fee, so fee/contract changes with N (the total is not exactly monotone in N: the search
    descends from the cost-based upper bound so the true largest N wins). If the book cannot supply N the result is
    limited to the available depth; if even 1 contract exceeds the budget (impossible at <= 99c and a >= $1 budget)
    N = 1 is returned. Empty book -> qty 0."""
    levels = [(p, s) for p, s in cap_asks(book_asks, max_slippage) if s > 0 and p > 0]
    if not levels:
        return SizingResult(0.0, 0.0, 0.0, budget, 0.0, False)
    depth = math.floor(sum(s for _, s in levels) + 1e-9)
    best = levels[0][0]
    ub = int(min(max(depth, 1), math.floor(budget / best + 1e-9) if budget > 0 else 1, max_qty))
    ub = max(ub, 1)

    def total_for(n: int) -> tuple[float, float]:
        est = walk_book(levels, float(n), "buy", "UP", fee_fn)
        return est.avg_price * est.filled_qty if est.avg_price is not None else 0.0, est.fee

    chosen = 1
    for n in range(ub, 0, -1):
        cost, fee = total_for(n)
        if cost + fee <= budget + 1e-9:
            chosen = n
            break
    cost, fee = total_for(chosen)
    budget_limited = depth > chosen
    return SizingResult(float(chosen), cost, fee, budget, float(depth), budget_limited)


@dataclass(slots=True)
class EntryPlan:
    qty: float  # contracts requested (0 if nothing to buy)
    est: Optional[ExecutionEstimate]  # entry walk for `qty`
    budget: Optional[float]  # dollars budget (None in contracts mode)


def plan_entry(
    asks: list[PriceLevel],
    direction: Direction,
    paper_cfg,
    contracts: float,
    fee_fn: Callable[[float, float], float],
) -> EntryPlan:
    """The single sizing entry point (scanner estimates, paper entry fills, replay).
    contracts mode: `contracts` contracts, walk ALL ask levels (legacy).
    dollars mode: size_for_budget on levels within paper_cfg.max_entry_slippage of the best ask, then walk for that N."""
    if getattr(paper_cfg, "sizing_mode", "contracts") != "dollars":
        return EntryPlan(contracts, walk_book(asks, contracts, "buy", direction, fee_fn) if asks else None, None)
    budget = float(paper_cfg.dollars_per_trade)
    capped = cap_asks(asks, paper_cfg.max_entry_slippage)
    sz = size_for_budget(capped, budget, fee_fn, None)
    if sz.qty <= 0:
        return EntryPlan(0.0, None, budget)
    return EntryPlan(sz.qty, walk_book(capped, sz.qty, "buy", direction, fee_fn), budget)


def take_profit_bid(
    entry_avg: float,
    entry_fee_pc: float,
    qty: float,
    pct: float,
    fee_fn,
    price_ranges: Optional[list[dict]] = None,
    cap: float = 0.99,
) -> float:
    """Lowest valid tick price p with  p - entry_avg - entry_fee_pc - exit_fee(p)/qty >= pct * (entry_avg + entry_fee_pc),
    where exit_fee(p) = fee_fn(p, qty) (same cent-rounded order fee as everywhere else). Capped at `cap`."""
    cost = entry_avg + entry_fee_pc
    need = pct * cost
    p0 = cost + need  # exit fee >= 0, so the answer is never below this
    tk = tick_size(p0, price_ranges)
    p = round(math.ceil(p0 / tk - 1e-9) * tk, 6)
    for _ in range(2000):
        if p >= cap - 1e-9:
            return cap
        if p - cost - fee_fn(p, qty) / qty >= need - 1e-9:
            return round(p, 6)
        p = round(p + tick_size(p + 1e-7, price_ranges), 6)
    return cap


def max_net_gain_pct(entry_avg: float, entry_fee_pc: float, qty: float, fee_fn, cap: float = 0.99) -> float:
    """Best achievable net gain (fraction of entry cost) after the round-trip fees on `qty` contracts: selling at `cap` (0.99)."""
    cost = entry_avg + entry_fee_pc
    if cost <= 0 or qty <= 0:
        return 0.0
    return max(0.0, (cap - cost - fee_fn(cap, qty) / qty) / cost)


def min_tick(price_ranges: Optional[list[dict]] = None) -> float:
    """Smallest valid tick step of the market (0.001 for the default tapered ladder)."""
    steps: list[float] = []
    for r in price_ranges or []:
        try:
            st = float(r["step"])
        except (KeyError, TypeError, ValueError):
            continue
        if st > 0:
            steps.append(st)
    return min(steps) if steps else 0.001


def stop_loss_bid(
    entry_avg_ask: float,
    entry_fee_per_contract: float,
    qty: float,
    stop_pct: float,
    fee_fn,
    price_ranges: Optional[list[dict]] = None,
) -> float:
    """HIGHEST valid tick price p such that selling `qty` contracts at p loses at least `stop_pct` of entry cost:
        cost - (p - fee_fn(p, qty)/qty) >= stop_pct * cost,   cost = entry_avg_ask + entry_fee_per_contract
    (same cent-rounded exit fee as take_profit_bid). Floored at the minimum tick. A bid <= this price means the stop is hit."""
    cost = entry_avg_ask + entry_fee_per_contract
    floor_p = min_tick(price_ranges)
    limit = cost * (1.0 - stop_pct)  # net proceeds per contract allowed at the stop
    if limit <= floor_p:
        return floor_p
    # fee >= 0, so p = limit always qualifies; scan upward (the exit fee lets p sit above `limit`) and keep the highest hit
    tk = tick_size(limit, price_ranges)
    p = max(floor_p, round(math.floor(limit / tk + 1e-9) * tk, 6))
    best = p
    top = min(0.99, limit + 0.10)
    for _ in range(2000):
        if p > top + 1e-9:
            break
        if cost - (p - fee_fn(p, qty) / qty) >= stop_pct * cost - 1e-9:
            best = p
        p = round(p + tick_size(p + 1e-7, price_ranges), 6)
    return round(best, 6)
