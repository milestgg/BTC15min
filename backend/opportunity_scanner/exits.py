"""Exit conditions for active signals. At most one reason is reported (first match, risk-first order)."""

from __future__ import annotations

import logging
from typing import Optional

from backend.core.config import Settings
from backend.core.models import AnalysisSnapshot, ContractQuote, ExitAlert, FairValue, KalshiMarket, Signal
from backend.pricing.fees import make_fee_fn
from backend.pricing.hold import hold_confidence, hold_step

log = logging.getLogger(__name__)
_NOBID_LOGGED: set[str] = set()


def update_hold(
    signal: Signal, now: float, fv: Optional[FairValue], quote: Optional[ContractQuote], settings: Settings,
    events: Optional[list] = None,
) -> bool:
    """Advance the signal's HOLD-to-settlement state (hysteresis) from the shared fair value; returns the new state.
    Appends an ExitAlert-like event (reason "hold_start"/"hold_end"; NOT an exit) to `events` on a transition."""
    ex = settings.exits
    conf = hold_confidence(fv, signal.direction, ex.hold_use_band_low)
    was = signal.hold_active
    now_active = hold_step(was, conf, ex)
    bid = quote.bid if quote is not None else None
    if now_active and not was and ex.hold_min_bid_check:
        # entering HOLD needs a bid to exist and sit above the stop, so the stop-loss keeps working
        if bid is None or (ex.stop_loss_enabled and signal.stop_loss_bid is not None and bid <= signal.stop_loss_bid + 1e-9):
            now_active = False
    signal.hold_confidence = conf
    if now_active != was:
        signal.hold_active = now_active
        if now_active:
            signal.hold_since = now
            msg = f"Holding to settlement: {conf * 100:.0f}% chance to finish in the money"
        else:
            msg = ("Hold ended: " + (f"confidence {conf * 100:.0f}% < {ex.hold_exit_prob * 100:.0f}%" if conf is not None else "no fair value")
                   + "; normal exit rules resume")
        if events is not None:
            events.append(ExitAlert(signal_id=signal.id, ts=now, reason="hold_start" if now_active else "hold_end", detail=msg, bid=bid))
    return now_active

SOFT_REASONS = frozenset({"reversal_decay", "orderflow_flip"})



def signal_working(signal: Signal, bid: Optional[float], market: Optional[KalshiMarket], settings: Settings) -> bool:
    """Signal-level "working" test: btc_target reached (latched) or the bid nets >= 0 after round-trip fees for the signal's
    sized quantity (entry at the signal ask). The paper trader repeats the test per policy trade from its own fills."""
    if not settings.exits.soft_exits_only_when_not_working:
        return False
    if signal.btc_target_hit_ts is not None:
        return True
    if bid is None:
        return False
    qty = signal.quantity if signal.quantity > 0 else 1.0
    mult = market.fee_multiplier if market is not None and market.ticker == signal.ticker else 1.0
    fee = make_fee_fn(settings.kalshi, mult)
    cost = signal.entry_ask + fee(signal.entry_ask, qty) / qty
    return bid - cost - fee(bid, qty) / qty >= -1e-9


def check_exits(
    signal: Signal,
    now: float,
    analysis: Optional[AnalysisSnapshot],
    fv: Optional[FairValue],
    quote: Optional[ContractQuote],
    market: Optional[KalshiMarket],
    settings: Settings,
    data_ok: bool = True,
    defensive_only: bool = False,
    hold_events: Optional[list] = None,
) -> Optional[ExitAlert]:
    """PRIORITY of a trade that is ARMED for the trailing take-profit (exits.trailing_*): nothing but (1) the hard stop-loss,
    (2) invalidation, (3) the breakeven / trail-floor stop, (4) the expiry buffer and (5) HOLD-mode settlement may close it;
    reversal_decay, orderflow_flip and max_hold are suppressed (the paper trader enforces this per policy trade); the only
    profit exit is the trail trigger. Fixed take_profit / target_bid / btc_target alerts are informational for policy trades.

    Order: expiry, stop_loss, invalidation, take_profit, target_bid, btc_target, edge_lost, reversal_decay, orderflow_flip, max_hold.

    stop_loss (bid <= signal.stop_loss_bid, or no bid at all for exits.stop_no_bid_s) needs only the book, so it is
    evaluated even when data_ok is False and also under defensive_only.
    When data_ok is False only time-based exits (expiry, max_hold) and the stop are evaluated, because stale analysis
    zeroes reversal scores and would produce spurious exits.

    HOLD to settlement (exits.hold_*): while update_hold() says the contract is very likely to finish in the money, every
    reason in HOLD_SUPPRESSED is skipped; stop_loss (bid <= stop) always applies. The no-bid stop is skipped only inside the
    final settlement-averaging window (nothing to sell into; the contract is held to settlement)."""
    ex = settings.exits
    holding = update_hold(signal, now, fv, quote, settings, hold_events)
    up = signal.direction == "UP"
    bid = quote.bid if quote is not None else None
    tau = market.tau(now) if market is not None and market.ticker == signal.ticker else max(0.0, signal.tau_s - (now - signal.ts))

    def alert(reason: str, detail: str) -> ExitAlert:
        return ExitAlert(signal_id=signal.id, ts=now, reason=reason, detail=detail, bid=bid)

    window = float(market.settlement_window_s or 60) if market is not None and market.ticker == signal.ticker else 60.0
    if tau < ex.expiry_buffer_s and not holding:
        return alert("expiry", f"{tau:.0f}s to close < expiry buffer {ex.expiry_buffer_s:.0f}s")
    if ex.stop_loss_enabled:
        if bid is None:
            if signal.no_bid_since is None:
                signal.no_bid_since = now
            elif now - signal.no_bid_since >= ex.stop_no_bid_s - 1e-9:
                if holding and tau <= window:
                    if signal.id not in _NOBID_LOGGED:
                        if len(_NOBID_LOGGED) > 2000:
                            _NOBID_LOGGED.clear()
                        _NOBID_LOGGED.add(signal.id)
                        log.info("HOLD: no bids in final settlement window for signal %s (tau %.0fs): holding to settlement", signal.id[:8], tau)
                else:
                    return alert("stop_loss", f"no bids for {now - signal.no_bid_since:.0f}s ≥ {ex.stop_no_bid_s:.0f}s: stop loss (no bids)")
        else:
            signal.no_bid_since = None
            if signal.stop_loss_bid is not None and bid <= signal.stop_loss_bid + 1e-9:
                pct = signal.stop_loss_pct if signal.stop_loss_pct is not None else ex.stop_loss_pct
                return alert("stop_loss", f"Bid {bid:.3f} ≤ stop {signal.stop_loss_bid:.3f} (−{pct * 100:.0f}% net)")
    if holding:
        return None  # HOLD mode: every remaining reason is suppressed
    if data_ok and analysis is not None and signal.btc_target is not None and signal.btc_target_hit_ts is None:
        # latch: once the official BRTI reached btc_target the position stays "working" (also while only defensive checks run)
        if (up and analysis.price >= signal.btc_target) or (not up and analysis.price <= signal.btc_target):
            signal.btc_target_hit_ts = now
    working = signal_working(signal, bid, market, settings)
    signal.working = working
    if data_ok and analysis is not None:
        px = analysis.price
        if signal.btc_invalidation is not None and ((up and px <= signal.btc_invalidation) or (not up and px >= signal.btc_invalidation)):
            return alert("invalidation", f"BTC {px:,.0f} broke invalidation {signal.btc_invalidation:,.0f}")
        # defensive_only skips the profit-type reasons (take_profit, target_bid, btc_target, edge_lost)
        if not defensive_only and bid is not None and signal.take_profit_bid is not None and ex.take_profit_enabled and bid >= signal.take_profit_bid - 1e-9:
            pct = signal.take_profit_pct if signal.take_profit_pct is not None else ex.take_profit_pct
            if ex.trailing_enabled:  # informational: policy trades only ARM their trailing take-profit here
                return alert("take_profit", f"Take-profit reached — trailing: bid {bid:.3f} ≥ {signal.take_profit_bid:.3f} (+{pct * 100:.0f}% net)")
            return alert("take_profit", f"Bid {bid:.3f} ≥ take-profit {signal.take_profit_bid:.3f} (+{pct * 100:.0f}% net)")
        if not defensive_only and bid is not None and signal.projected_exit_bid is not None and bid >= signal.projected_exit_bid - 1e-9:
            return alert("target_bid", f"bid {bid:.3f} reached projected exit bid {signal.projected_exit_bid:.3f}")
        if not defensive_only and signal.btc_target is not None and ((up and px >= signal.btc_target) or (not up and px <= signal.btc_target)):
            return alert("btc_target", f"BTC {px:,.0f} reached target {signal.btc_target:,.0f}")
        if not defensive_only and fv is not None and bid is not None:
            val = fv.up_value if up else fv.down_value
            if val - bid < ex.edge_lost_margin:
                return alert("edge_lost", f"bid {bid:.3f} >= model value {val:.3f} (margin {ex.edge_lost_margin:.3f}); take profit")
        rs = analysis.bullish if up else analysis.bearish
        if not working and rs is not None and rs.score <= signal.reversal_score - ex.reversal_drop_points:
            return alert("reversal_decay", f"reversal score {rs.score:.0f} fell {signal.reversal_score - rs.score:.0f} pts from {signal.reversal_score:.0f}")
        of = analysis.orderflow
        raw_flip = False
        if not working and of is not None and of.obi is not None and ex.orderflow_flip_enabled:
            raw_flip = (of.obi <= -ex.orderflow_flip_obi and of.cvd_slope < 0) if up else (of.obi >= ex.orderflow_flip_obi and of.cvd_slope > 0)
        if not raw_flip:
            signal.of_flip_since = None  # the flip must hold CONTINUOUSLY for orderflow_flip_persist_s
        else:
            if ex.orderflow_flip_persist_s > 0 and signal.of_flip_since is None:
                signal.of_flip_since = now
            if ex.orderflow_flip_persist_s <= 0 or now - signal.of_flip_since >= ex.orderflow_flip_persist_s - 1e-9:
                return alert("orderflow_flip", f"order flow flipped against {signal.direction}: OBI {of.obi:+.2f}, CVD slope {of.cvd_slope:+.2f}")
    if now - signal.ts >= signal.max_hold_s:
        if working and not signal.max_hold_extended and ex.max_hold_extend_when_working_s > 0:
            signal.max_hold_s += ex.max_hold_extend_when_working_s  # once
            signal.max_hold_extended = True
            return None
        return alert("max_hold", f"held {now - signal.ts:.0f}s >= max hold {signal.max_hold_s:.0f}s")
    return None
