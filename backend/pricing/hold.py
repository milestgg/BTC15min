"""Hold-to-settlement decision: confidence that a held contract finishes in the money, with hysteresis.

Confidence uses the shared per-tick FairValue (official-BRTI-based settlement model: observed in-window samples, basis
uncertainty, vol band). For UP it is p_up_low (lowest probability across the vol band) or p_up; for DOWN it is
1 - p_up_high or down_value. Enter HOLD at >= hold_enter_prob, leave below hold_exit_prob.
"""

from __future__ import annotations

from typing import Optional

from backend.core.config import ExitCfg
from backend.core.models import FairValue

# Exit reasons suppressed while in HOLD mode. stop_loss is never suppressed (except the no-bid rule in the final window).
HOLD_SUPPRESSED = frozenset({
    "take_profit", "target_bid", "btc_target", "edge_lost", "reversal_decay", "orderflow_flip", "invalidation",
    "max_hold", "expiry",
})


def hold_confidence(fv: Optional[FairValue], direction: str, use_band_low: bool = True) -> Optional[float]:
    """P(contract of `direction` settles in the money); the lowest across the vol band when use_band_low."""
    if fv is None:
        return None
    if direction == "UP":
        return fv.p_up_low if use_band_low else fv.up_value
    return (1.0 - fv.p_up_high) if use_band_low else fv.down_value


def hold_step(active: bool, conf: Optional[float], ex: ExitCfg) -> bool:
    """Hysteresis: new HOLD state. Unknown confidence (no fair value) leaves HOLD (conservative)."""
    if not ex.hold_to_settle_enabled or conf is None:
        return False
    if active:
        return conf >= ex.hold_exit_prob - 1e-12
    return conf >= ex.hold_enter_prob - 1e-12
