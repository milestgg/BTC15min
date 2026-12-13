"""Entry-timing gates: plain threshold rules on top of the scanner's existing gates (no learned model).

They answer "is NOW a good moment to buy this side?" - order flow supports it, the contract is not a falling knife, BTC is moving
our way, the reversal is confirmed, the edge survives the volatility band, the stop is not inside the noise, it is not too early.
Every gate is optional (0 / false = off) and returns a plain-English failure message; the numbers behind the defaults are in
config/settings.yaml and docs/ENTRY_STUDY.md. Features come from `entry_features` (shared with the offline study).
"""

from __future__ import annotations

from typing import Optional

from backend.core.config import Settings
from backend.core.models import AnalysisSnapshot, ContractEvaluation, Direction, KalshiMarket
from backend.opportunity_scanner.entry_features import EntryFeatures, EntryHistory, compute_entry_features
from backend.opportunity_scanner.targets import atr_for

# Switch every entry-timing gate off (used by the entry study so it can sample raw candidates, and by tests of the old behaviour).
NEUTRAL_OVERRIDES: dict = {
    "require_flow_alignment": False, "min_flow_obi": 0.0, "contract_momentum_s": 0.0, "min_contract_momentum": 0.0,
    "btc_momentum_s": 0.0, "min_btc_momentum_atr": 0.0, "require_confirmed_reversal": False, "min_move_off_extreme_atr": 0.5,
    "require_fv_low_above_ask": False, "min_fv_low_edge": 0.0, "min_invalidation_distance_atr": 0.0, "max_time_remaining_s": 0.0,
}

ENTRY_GATE_MESSAGES = (
    "order flow against", "contract falling", "btc not confirming", "reversal not confirmed", "edge not robust", "stop too close",
)


def any_entry_gate_enabled(settings: Settings) -> bool:
    sc = settings.scanner
    return bool(
        sc.require_flow_alignment or sc.contract_momentum_s > 0 or sc.btc_momentum_s > 0 or sc.require_confirmed_reversal
        or sc.require_fv_low_above_ask or sc.min_invalidation_distance_atr > 0 or sc.max_time_remaining_s > 0
    )


def _c(x: float) -> str:
    return f"{x * 100:+.1f}¢"


def entry_gate_failures(
    d: Direction,
    ev: ContractEvaluation,
    analysis: AnalysisSnapshot,
    hist: EntryHistory,
    market: KalshiMarket,
    now: float,
    settings: Settings,
    feats: Optional[EntryFeatures] = None,
) -> list[tuple[float, str]]:
    """[(shortfall in [0, 1], message)] for every enabled entry-timing gate this side fails right now. Missing data fails a gate
    that needs it (we do not enter on a rule we cannot evaluate)."""
    sc = settings.scanner
    out: list[tuple[float, str]] = []
    if not any_entry_gate_enabled(settings):
        return out
    atr = atr_for(analysis, settings)
    f = feats or compute_entry_features(d, analysis, hist, now, atr, settings, ev.btc_invalidation, ev.btc_target)

    def fail(sf: float, msg: str) -> None:
        out.append((min(1.0, max(0.0, sf)), msg))

    if sc.require_flow_alignment:
        if f.obi_signed is None:
            fail(1.0, f"order flow against {d}: no order-book imbalance reading")
        elif f.obi_signed <= sc.min_flow_obi + 1e-12:
            fail(0.5 + 0.5 * min(1.0, (sc.min_flow_obi - f.obi_signed) / 0.5), f"order flow against {d}: book imbalance {f.obi_signed:+.2f} for {d} (needs > {sc.min_flow_obi:+.2f})")
    if sc.contract_momentum_s > 0:
        k = int(round(sc.contract_momentum_s))
        chg = hist.bid_change(d, now, sc.contract_momentum_s)
        if chg is None:
            fail(1.0, f"contract falling: no {d} bid history for the last {k}s")
        elif chg < sc.min_contract_momentum - 1e-9:
            fail(min(1.0, (sc.min_contract_momentum - chg) / 0.05), f"contract falling: {d} bid {_c(chg)} over {k}s (needs >= {_c(sc.min_contract_momentum)})")
    if sc.btc_momentum_s > 0:
        k = int(round(sc.btc_momentum_s))
        ch = hist.btc_change(now, sc.btc_momentum_s)
        if ch is None:
            fail(1.0, f"BTC not confirming: no official BRTI history for the last {k}s")
        else:
            mom = f.sgn * ch / f.atr
            if mom < sc.min_btc_momentum_atr - 1e-9:
                fail(min(1.0, (sc.min_btc_momentum_atr - mom) / 1.0), f"BTC not confirming: {mom:+.2f} ATR over {k}s in the {d} direction (needs >= {sc.min_btc_momentum_atr:+.2f})")
    if sc.require_confirmed_reversal:
        off = f.off_extreme_atr
        confirmed = bool(f.struct_event) or (off is not None and off >= sc.min_move_off_extreme_atr - 1e-9)
        if not confirmed:
            offs = "no swept extreme" if off is None else f"only {off:+.2f} ATR off the swept extreme"
            fail(0.6, f"reversal not confirmed: no CHoCH/BOS and {offs} (needs a CHoCH/BOS or >= {sc.min_move_off_extreme_atr:.2f} ATR)")
    if sc.require_fv_low_above_ask:
        low, ask = ev.fair_value_low, ev.quote.ask
        if low is not None and ask is not None and low < ask + sc.min_fv_low_edge - 1e-9:
            fail(min(1.0, (ask + sc.min_fv_low_edge - low) / 0.10), f"edge not robust: fair-value low {low:.3f} < ask {ask:.3f}" + (f" + {sc.min_fv_low_edge:.3f}" if sc.min_fv_low_edge else "") + " (cheap only under some volatility assumptions)")
    if sc.min_invalidation_distance_atr > 0 and f.inv_dist_atr is not None and f.inv_dist_atr < sc.min_invalidation_distance_atr - 1e-9:
        fail(min(1.0, (sc.min_invalidation_distance_atr - f.inv_dist_atr) / max(sc.min_invalidation_distance_atr, 1e-9)),
             f"stop too close: invalidation {f.inv_dist_atr:.2f} ATR away < min {sc.min_invalidation_distance_atr:.2f} ATR (noise would stop the trade)")
    if sc.max_time_remaining_s > 0:
        tau = market.tau(now)
        if tau > sc.max_time_remaining_s + 1e-9:
            fail(min(1.0, (tau - sc.max_time_remaining_s) / sc.max_time_remaining_s), f"time remaining {tau:.0f}s > max {sc.max_time_remaining_s:.0f}s (too early in the window)")
    return out
