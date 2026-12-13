"""Opportunity scanner: per-contract evaluation, gating, signal lifecycle.

Undervaluation = model fair value (base) - executable ask. A cheap contract is NOT undervalued by itself.
The setup labels "combined" / "settlement_undervaluation" additionally require the LOW end of the
volatility band to be >= ask (the contract is cheap under every volatility assumption).

projected_exit_bid choice: among projection points with horizon <= max_hold_s, the point at
`scanner.preferred_exit_horizon_s` (60 s) if present, otherwise the point with the largest horizon <= max_hold_s.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, field
from typing import Optional

from backend.core.config import Settings
from backend.core.models import (
    AnalysisSnapshot,
    ContractEvaluation,
    ContractQuote,
    Direction,
    ExitAlert,
    FairValue,
    KalshiBook,
    KalshiMarket,
    Projection,
    ProjectionPoint,
    ReversalScore,
    Signal,
)
from backend.opportunity_scanner.entry_features import EntryHistory
from backend.opportunity_scanner.entry_gates import entry_gate_failures
from backend.opportunity_scanner.exits import check_exits
from backend.pricing.execution import contract_quote, plan_entry, stop_loss_bid, take_profit_bid, tick_size, walk_book  # noqa: F401 (re-exported)
from backend.pricing.fees import kalshi_fee, make_fee_fn

log = logging.getLogger(__name__)
DIRECTIONS: tuple[Direction, ...] = ("UP", "DOWN")


@dataclass
class ScanResult:
    evaluations: dict[Direction, ContractEvaluation]
    new_signals: list[Signal] = field(default_factory=list)
    exit_alerts: list[ExitAlert] = field(default_factory=list)
    active_signals: list[Signal] = field(default_factory=list)
    no_trade_reasons: list[str] = field(default_factory=list)
    updated_signals: list[Signal] = field(default_factory=list)  # signals whose status changed this step
    hold_events: list[ExitAlert] = field(default_factory=list)  # hold_start / hold_end (NOT exits)


def _clip(x: float) -> float:
    return max(0.0, min(1.0, x))


def _cents(x: float) -> str:
    return f"{x * 100:.1f}¢"


def _c(x: float) -> str:
    """Threshold in cents without trailing zeros (3¢, 2.5¢)."""
    return f"{x * 100:g}¢"


def _pct(x: float, sign: bool = False) -> str:
    return f"{x * 100:+.0f}%" if sign else f"{x * 100:.0f}%"


def pick_exit_point(projection: Optional[Projection], settings: Settings) -> Optional[ProjectionPoint]:
    if projection is None:
        return None
    mh = settings.scanner.max_hold_s
    pts = [p for p in projection.points if p.horizon_s <= mh]
    if not pts:
        return None
    for p in pts:
        if p.horizon_s == settings.scanner.preferred_exit_horizon_s:
            return p
    return max(pts, key=lambda p: p.horizon_s)


def _reversal_reasons(rs: Optional[ReversalScore], limit: int = 3) -> list[str]:
    if rs is None:
        return []
    out: list[str] = []
    if rs.thesis:
        out.append(rs.thesis)
    facs = sorted((f for f in rs.factors if f.enabled and f.points > 0), key=lambda f: f.points, reverse=True)
    for f in facs[:limit]:
        if f.reasons:
            out.append(f"{f.factor} ({f.points:.0f}/{f.max_points:.0f}): {f.reasons[0]}")
    return out


def _evaluate(
    direction: Direction,
    analysis: AnalysisSnapshot,
    fv: Optional[FairValue],
    quote: ContractQuote,
    book: Optional[KalshiBook],
    market: KalshiMarket,
    projection: Optional[Projection],
    now: float,
    settings: Settings,
    data_ok: bool = True,
    data_reasons: Optional[list[str]] = None,
) -> tuple[ContractEvaluation, list[float]]:
    """Returns (evaluation, shortfalls parallel to evaluation.failed_gates)."""
    sc = settings.scanner
    up = direction == "UP"
    tau = market.tau(now)
    gates: list[tuple[float, str]] = []

    def fail(shortfall: float, msg: str) -> None:
        gates.append((min(1.0, max(0.0, shortfall)), msg))

    rs = analysis.bullish if up else analysis.bearish
    score = rs.score if rs is not None else 0.0

    if fv is not None:
        base = fv.up_value if up else fv.down_value
        low = fv.p_up_low if up else 1.0 - fv.p_up_high
        high = fv.p_up_high if up else 1.0 - fv.p_up_low
    else:
        base = low = high = None

    ask = quote.ask
    undervaluation = (base - ask) if (base is not None and ask is not None) else None
    undervaluation_pct = (undervaluation / ask) if (undervaluation is not None and ask) else None

    # --- entry walk -------------------------------------------------------
    fee_fn = make_fee_fn(settings.kalshi, market.fee_multiplier)
    qty = sc.contracts_per_trade
    budget: Optional[float] = None
    est = None
    if book is not None and book.valid:
        plan = plan_entry(book.asks(direction), direction, settings.paper, sc.contracts_per_trade, fee_fn)
        qty, est, budget = plan.qty, plan.est, plan.budget
        if qty <= 0:
            qty = sc.contracts_per_trade if budget is None else 1.0
            est = None
    stake = (est.avg_price * est.filled_qty + est.fee) if (est is not None and est.avg_price is not None) else None
    entry_avg = est.avg_price if est is not None else None
    entry_fee_pc = (est.fee / est.filled_qty) if (est is not None and est.filled_qty > 0) else 0.0

    # --- exit side --------------------------------------------------------
    pt = pick_exit_point(projection, settings)
    exit_bid = (pt.exit_bid_up if up else pt.exit_bid_down) if pt is not None else None
    inv_bid = projection.invalidation_bid if projection is not None else None
    exit_fee_pc = kalshi_fee(exit_bid, qty, *_fee_args(settings, market)) / qty if exit_bid else 0.0
    inv_fee_pc = kalshi_fee(inv_bid, qty, *_fee_args(settings, market)) / qty if inv_bid else 0.0

    # take-profit price and the realistic (effective) exit: you sell at TP once the bid gets there
    tp_bid: Optional[float] = None
    if settings.exits.take_profit_enabled and entry_avg is not None:
        tp_bid = take_profit_bid(entry_avg, entry_fee_pc, qty, settings.exits.take_profit_pct, fee_fn, market.price_ranges)
    eff_bid = exit_bid
    if exit_bid is not None and tp_bid is not None:
        eff_bid = min(exit_bid, tp_bid)
    eff_fee_pc = kalshi_fee(eff_bid, qty, *_fee_args(settings, market)) / qty if eff_bid else 0.0
    exit_fee_pc = eff_fee_pc  # est_fees / net upside are based on the effective exit

    net_upside = None
    if eff_bid is not None and entry_avg is not None:
        net_upside = eff_bid - entry_avg - entry_fee_pc - eff_fee_pc
    net_upside_pct = (net_upside / (entry_avg + entry_fee_pc)) if (net_upside is not None and entry_avg is not None and entry_avg + entry_fee_pc > 0) else None
    # hard stop: the trade is exited at the stop at the latest, so it caps the modeled downside
    sl_bid: Optional[float] = None
    if settings.exits.stop_loss_enabled and entry_avg is not None:
        sl_bid = stop_loss_bid(entry_avg, entry_fee_pc, qty, settings.exits.stop_loss_pct, fee_fn, market.price_ranges)
    downside = None
    if entry_avg is not None:
        cost = entry_avg + entry_fee_pc
        exit_vals: list[float] = []
        if inv_bid is not None:
            exit_vals.append(inv_bid - inv_fee_pc)
        if sl_bid is not None:
            exit_vals.append(sl_bid - kalshi_fee(sl_bid, qty, *_fee_args(settings, market)) / qty)
        if exit_vals:
            downside = cost - max(exit_vals)
    rr = None
    if net_upside is not None and downside is not None:
        rr = net_upside / max(downside, 0.01)

    spread = quote.spread
    # --- components -------------------------------------------------------
    spread_score = _clip(1.0 - spread / sc.max_spread) if (spread is not None and sc.max_spread > 0) else 0.0
    depth_score = _clip(quote.ask_depth / sc.liquidity_target_contracts) if sc.liquidity_target_contracts > 0 else 0.0
    denom = max(sc.time_full_score_s - sc.min_time_remaining_s, 1e-9)
    comps = {
        "reversal": _clip(score / 100.0),
        "valuation": max(_clip((undervaluation or 0.0) / sc.valuation_full_scale), _clip((undervaluation_pct or 0.0) / sc.valuation_full_scale_pct)),
        "upside": max(_clip((net_upside or 0.0) / sc.upside_full_scale), _clip((net_upside_pct or 0.0) / sc.upside_full_scale_pct)),
        "liquidity": 0.5 * spread_score + 0.5 * depth_score,
        "time": _clip((tau - sc.min_time_remaining_s) / denom),
    }
    wsum = sum(sc.weights.values()) or 1.0
    opp = 100.0 * sum(sc.weights.get(k, 0.0) * v for k, v in comps.items()) / wsum

    # --- setup type -------------------------------------------------------
    val_ok = (
        undervaluation is not None
        and (undervaluation >= sc.undervaluation_display_min or (undervaluation_pct or 0.0) >= sc.undervaluation_display_min_pct)
        and low is not None
        and ask is not None
        and low >= ask
    )
    rev_ok = score >= sc.reversal_display_min
    if val_ok and rev_ok:
        setup = "combined"
    elif val_ok:
        setup = "settlement_undervaluation"
    elif rev_ok and net_upside is not None and net_upside > 0:
        setup = "reversal_opportunity"
    else:
        setup = "none"

    # --- gates ------------------------------------------------------------
    if not data_ok:
        fail(1.0, "data not OK: " + ("; ".join(data_reasons) if data_reasons else "stale or invalid feed"))
    if fv is None:
        fail(1.0, "fair value unavailable (no strike / reference price)")
    if ask is None:
        fail(1.0, f"no executable ask for {direction}")
    if score < sc.min_reversal_score:
        fail((sc.min_reversal_score - score) / sc.min_reversal_score, f"reversal score {score:.0f} < min {sc.min_reversal_score:.0f}")
    if opp < sc.min_opportunity_score:
        fail((sc.min_opportunity_score - opp) / sc.min_opportunity_score, f"opportunity score {opp:.0f} < min {sc.min_opportunity_score:.0f}")
    if undervaluation is not None and undervaluation < sc.min_undervaluation - 1e-12 and (undervaluation_pct or 0.0) < sc.min_undervaluation_pct - 1e-12:
        word = "undervalued" if undervaluation >= 0 else "overvalued by"
        shown = undervaluation if undervaluation >= 0 else -undervaluation
        shown_pct = (undervaluation_pct if undervaluation >= 0 else -(undervaluation_pct or 0.0)) or 0.0
        sf = min(
            (sc.min_undervaluation - undervaluation) / max(sc.min_undervaluation, 1e-9),
            (sc.min_undervaluation_pct - (undervaluation_pct or 0.0)) / max(sc.min_undervaluation_pct, 1e-9),
        ) / 2.0
        fail(sf, f"{word} {_cents(shown)} ({_pct(shown_pct)}) < min {_c(sc.min_undervaluation)} or {_pct(sc.min_undervaluation_pct)}")
    if projection is None or projection.btc_target is None:
        fail(1.0, "no BTC target at least %.2f ATR away" % sc.min_target_distance_atr)
    if net_upside is None:
        if ask is not None and fv is not None:
            fail(1.0, "net upside unavailable (no projection point within max hold / no fill)")
    elif net_upside < sc.min_net_upside - 1e-12 and (net_upside_pct or 0.0) < sc.min_net_upside_pct - 1e-12:
        sf = min(
            (sc.min_net_upside - net_upside) / max(sc.min_net_upside, 1e-9),
            (sc.min_net_upside_pct - (net_upside_pct or 0.0)) / max(sc.min_net_upside_pct, 1e-9),
        ) / 2.0
        fail(sf, f"net upside {_cents(net_upside)} ({_pct(net_upside_pct or 0.0, True)}) < min {_c(sc.min_net_upside)} or {_pct(sc.min_net_upside_pct, True)}")
    if spread is not None and spread > sc.max_spread + 1e-9:
        fail((spread - sc.max_spread) / max(sc.max_spread, 1e-9), f"spread {_cents(spread)} > max {_cents(sc.max_spread)}")
    if rr is None:
        if ask is not None and fv is not None:
            fail(1.0, "risk/reward unavailable (no invalidation bid" + ("" if settings.exits.stop_loss_enabled else " / stop loss disabled") + ")")
    elif rr < sc.min_risk_reward:
        fail((sc.min_risk_reward - rr) / max(sc.min_risk_reward, 1e-9), f"risk/reward {rr:.2f} < min {sc.min_risk_reward:.2f}")
    if tau < sc.min_time_remaining_s:
        fail((sc.min_time_remaining_s - tau) / sc.min_time_remaining_s, f"time remaining {tau:.0f}s < min {sc.min_time_remaining_s:.0f}s")
    if ask is not None and not (sc.min_entry_price <= ask <= sc.max_entry_price):
        fail(1.0, f"entry ask {ask:.3f} outside [{sc.min_entry_price:.2f}, {sc.max_entry_price:.2f}]")
    if ask is not None and (est is None or not est.fully_filled):
        got = est.filled_qty if est is not None else 0.0
        fail(1.0 - got / qty, f"ask depth {got:.0f} < {qty:.0f} contracts needed")
    gates.sort(key=lambda g: g[0], reverse=True)

    # --- explanation ------------------------------------------------------
    expl = _reversal_reasons(rs)
    if base is not None and ask is not None:
        diff = base - ask
        verdict = f"{abs(diff) * 100:.0f}¢ undervalued" if diff >= 0 else f"{abs(diff) * 100:.0f}¢ overvalued"
        expl.append(f"{direction} contract ask {ask:.2f} vs model {base:.2f} (band {low:.2f}–{high:.2f}) → {verdict}")
    if net_upside is not None and projection is not None and pt is not None and exit_bid is not None:
        tgt = f"BTC reaches {projection.btc_target:,.0f}" if projection.btc_target is not None else "price holds"
        s = f"If {tgt} within {pt.horizon_s}s, exit bid ~{eff_bid:.2f} → net {'+' if net_upside >= 0 else ''}{net_upside * 100:.0f}¢/contract after fees"
        if rr is not None:
            s += f", risk/reward {rr:.1f}"
        expl.append(s)
    if tp_bid is not None:
        s = f"Take profit at {_cents(tp_bid)} (+{settings.exits.take_profit_pct * 100:.0f}% net after fees)"
        if exit_bid is not None and pt is not None:
            s += f"; model projects {_cents(exit_bid)} within {pt.horizon_s} s"
        expl.append(s)

    if sl_bid is not None:
        expl.append(f"Stop loss at {_cents(sl_bid)} (−{settings.exits.stop_loss_pct * 100:.0f}% after fees)")

    ev = ContractEvaluation(
        direction=direction,
        quote=quote,
        fair_value=base,
        fair_value_low=low,
        fair_value_high=high,
        undervaluation=undervaluation,
        reversal_score=score,
        opportunity_score=opp,
        components=comps,
        setup_type=setup,  # type: ignore[arg-type]
        btc_target=projection.btc_target if projection else None,
        target_source=projection.target_source if projection else "",
        btc_invalidation=projection.btc_invalidation if projection else None,
        projected_exit_bid=exit_bid,
        take_profit_bid=tp_bid,
        stop_loss_bid=sl_bid,
        effective_exit_bid=eff_bid,
        undervaluation_pct=undervaluation_pct,
        net_upside_pct=net_upside_pct,
        invalidation_bid=inv_bid,
        est_fees=entry_fee_pc + exit_fee_pc,
        net_upside=net_upside,
        downside=downside,
        risk_reward=rr,
        qualifies=not gates,
        failed_gates=[g[1] for g in gates],
        explanation=expl,
        quantity=qty if est is not None else 0.0,
        budget=budget,
        stake=stake,
    )
    return ev, [g[0] for g in gates]


def _fee_args(settings: Settings, market: KalshiMarket) -> tuple[float, float, str]:
    k = settings.kalshi
    coef = k.fee_taker_coefficient if k.assume_taker else k.fee_maker_coefficient
    return coef, market.fee_multiplier, k.fee_rounding


def evaluate_contract(
    direction: Direction,
    analysis: AnalysisSnapshot,
    fv: Optional[FairValue],
    quote: ContractQuote,
    book: Optional[KalshiBook],
    market: KalshiMarket,
    projection: Optional[Projection],
    now: float,
    settings: Settings,
    data_ok: bool = True,
    data_reasons: Optional[list[str]] = None,
) -> ContractEvaluation:
    """Evaluate one side. failed_gates lists every unmet qualifying gate, most limiting first.
    (Dedupe/cooldown gates are added by OpportunityScanner.step.)"""
    return _evaluate(direction, analysis, fv, quote, book, market, projection, now, settings, data_ok, data_reasons)[0]


class OpportunityScanner:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._active: dict[str, Signal] = {}
        self._last_signal_ts: dict[tuple[str, str], float] = {}
        self._ticker: Optional[str] = None
        self._pending_updates: list[Signal] = []
        self.hist = EntryHistory()  # rolling official-BRTI price / per-side bid history for the entry-timing gates

    # ------------------------------------------------------------------ #
    def update_settings(self, settings: Settings) -> None:
        self.settings = settings

    def active_signals(self) -> list[Signal]:
        return list(self._active.values())

    def on_market_change(self, new_market: KalshiMarket) -> None:
        """Expire all active signals of other markets (status 'expired', no exit alert)."""
        for sid, sig in list(self._active.items()):
            if sig.ticker != new_market.ticker:
                sig.status = "expired"
                sig.exit_reason = sig.exit_reason or "market_closed"
                sig.exit_ts = sig.exit_ts
                self._pending_updates.append(sig)
                del self._active[sid]
        self._ticker = new_market.ticker

    # ------------------------------------------------------------------ #
    def step(
        self,
        now: float,
        analysis: AnalysisSnapshot,
        fv: Optional[FairValue],
        book: Optional[KalshiBook],
        market: KalshiMarket,
        projections: dict[Direction, Projection],
        data_ok: bool,
        data_reasons: list[str],
        config_hash: str = "",
    ) -> ScanResult:
        st = self.settings
        if self._ticker != market.ticker:
            self.on_market_change(market)
        for sig in self._pending_updates:
            if sig.exit_ts is None:
                sig.exit_ts = now
        updated = list(self._pending_updates)
        self._pending_updates = []

        quotes = {d: contract_quote(book, d, st.scanner.depth_ticks, now, market.price_ranges) for d in DIRECTIONS}
        self.hist.update(now, analysis.price, quotes)

        # 1. exits for active signals -----------------------------------
        alerts: list[ExitAlert] = []
        hold_events: list[ExitAlert] = []
        for sid, sig in list(self._active.items()):
            a = check_exits(sig, now, analysis, fv, quotes[sig.direction], market, st, data_ok, hold_events=hold_events)
            if a is not None:
                sig.status = "exited"
                sig.exit_reason = a.reason
                sig.exit_ts = now
                alerts.append(a)
                updated.append(sig)
                del self._active[sid]

        # 2. evaluate both sides ----------------------------------------
        evals: dict[Direction, ContractEvaluation] = {}
        shortfalls: dict[Direction, list[float]] = {}
        for d in DIRECTIONS:
            ev, sf = _evaluate(d, analysis, fv, quotes[d], book, market, projections.get(d), now, st, data_ok, data_reasons)
            # entry-timing gates (order flow, contract / BTC momentum, confirmed reversal, robust edge, stop distance, time band)
            extra: list[tuple[float, str]] = entry_gate_failures(d, ev, analysis, self.hist, market, now, st)
            # dedupe / cooldown gates
            if any(s.ticker == market.ticker and s.direction == d for s in self._active.values()):
                extra.append((1.0, f"active {d} signal already open for {market.ticker}"))
            last = self._last_signal_ts.get((market.ticker, d))
            if last is not None and now - last < st.scanner.signal_cooldown_s:
                extra.append((1.0, f"cooldown: {st.scanner.signal_cooldown_s - (now - last):.0f}s left since last {d} signal"))
            if extra:
                merged = sorted(list(zip(sf, ev.failed_gates)) + extra, key=lambda g: g[0], reverse=True)  # most limiting first
                sf = [g[0] for g in merged]
                ev.failed_gates = [g[1] for g in merged]
                ev.qualifies = False
            evals[d] = ev
            shortfalls[d] = sf

        # 3. new signals --------------------------------------------------
        new: list[Signal] = []
        if data_ok:
            best_first = sorted((d for d in DIRECTIONS if evals[d].qualifies), key=lambda d: evals[d].opportunity_score, reverse=True)
            for d in best_first[:1]:  # never emit both directions in the same step
                sig = self._make_signal(d, evals[d], analysis, fv, market, now, config_hash)
                self._active[sig.id] = sig
                self._last_signal_ts[(market.ticker, d)] = now
                new.append(sig)

        # 4. NO TRADE reasons ---------------------------------------------
        reasons: list[str] = []
        if not new and not any(e.qualifies for e in evals.values()):
            ranked: list[tuple[float, str]] = []
            for d in DIRECTIONS:
                for sfall, msg in zip(shortfalls[d], evals[d].failed_gates):
                    ranked.append((sfall, f"{d}: {msg}"))
            ranked.sort(key=lambda r: r[0], reverse=True)
            if not data_ok:
                reasons.append("data not OK: " + ("; ".join(data_reasons) if data_reasons else "stale or invalid feed"))
                ranked = [r for r in ranked if "data not OK" not in r[1]]
            reasons.extend(m for _, m in ranked[:6])

        return ScanResult(
            evaluations=evals,
            new_signals=new,
            exit_alerts=alerts,
            hold_events=hold_events,
            active_signals=list(self._active.values()),
            no_trade_reasons=reasons,
            updated_signals=updated,
        )

    # ------------------------------------------------------------------ #
    def _make_signal(
        self,
        d: Direction,
        ev: ContractEvaluation,
        analysis: AnalysisSnapshot,
        fv: Optional[FairValue],
        market: KalshiMarket,
        now: float,
        config_hash: str,
    ) -> Signal:
        assert ev.quote.ask is not None and ev.fair_value is not None
        return Signal(
            id=uuid.uuid4().hex,
            ts=now,
            ticker=market.ticker,
            direction=d,
            setup_type=ev.setup_type,
            btc_price=analysis.price,
            strike=market.strike if market.strike is not None else (fv.strike if fv else 0.0),
            tau_s=market.tau(now),
            entry_ask=ev.quote.ask,
            fair_value=ev.fair_value,
            undervaluation=ev.undervaluation or 0.0,
            bull_score=analysis.bullish.score if analysis.bullish else 0.0,
            bear_score=analysis.bearish.score if analysis.bearish else 0.0,
            reversal_score=ev.reversal_score,
            opportunity_score=ev.opportunity_score,
            btc_target=ev.btc_target,
            btc_invalidation=ev.btc_invalidation,
            projected_exit_bid=ev.projected_exit_bid,
            take_profit_bid=ev.take_profit_bid,
            take_profit_pct=self.settings.exits.take_profit_pct if ev.take_profit_bid is not None else None,
            stop_loss_bid=ev.stop_loss_bid,
            stop_loss_pct=self.settings.exits.stop_loss_pct if ev.stop_loss_bid is not None else None,
            effective_exit_bid=ev.effective_exit_bid,
            undervaluation_pct=ev.undervaluation_pct,
            net_upside_pct=ev.net_upside_pct,
            invalidation_bid=ev.invalidation_bid,
            net_profit_est=ev.net_upside,
            downside_est=ev.downside,
            risk_reward=ev.risk_reward,
            max_hold_s=self.settings.scanner.max_hold_s,
            explanation=list(ev.explanation),
            config_hash=config_hash,
            quantity=ev.quantity,
            budget=ev.budget,
            stake=ev.stake,
        )
