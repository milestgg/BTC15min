"""Paper trading simulator (pure logic, injected clock).

Entry: signal at t -> fill attempt at t + execution_delay walking the ASK side of the recorded book for
`quantity`; best ask > signal.entry_ask + max_entry_slippage -> `not_filled`. Partial entry fills are kept if
paper.allow_partial else not_filled. Exit: alert at t -> attempt at t + delay walking the BID side; unfilled
remainder is retried every tick. If the market closes with the trade open it is settled at 1/0 from
`settle_estimate` (estimated settlement-average price in USD; UP wins iff >= strike) and flagged in `note`.
Fees: kalshi fee on each leg's fill (none at settlement). MFE/MAE use the executable best bid each tick.

Exit policies (paper.exit_policies): each signal opens one trade per policy; the entry fill is decided once and copied.
Each policy takes profit by itself from the live book (full TP, or trim a fraction at tp_pct then a runner that exits at
runner_tp_pct or at breakeven). Scanner exit alerts: DEFENSIVE reasons (invalidation, reversal_decay, orderflow_flip,
max_hold, expiry, stop_loss) close every policy's trade; PROFIT-type reasons (take_profit, target_bid, btc_target, edge_lost) do NOT
(the signal is then "shadowed": the engine keeps running defensive checks for it). With no policies configured a single
legacy "default" trade exits on any alert.

Hard stop-loss (exits.stop_loss_*): every trade also checks its OWN stop each tick from its own entry fill (independent of
scanner tracking): bid <= stop_loss_bid, or no bid for exits.stop_no_bid_s -> defensive exit walking the bid side (a stop
cannot guarantee the price on gaps; the walk models slippage). Policy trades also exit themselves at the expiry buffer,
so none is held into settlement; one that still reaches settlement (no bids to sell into) is recorded as 'settled_no_exit'.

Hold to settlement (exits.hold_*): each trade tracks its own HOLD mode from the shared per-tick fair value (confidence =
lowest vol-band probability of finishing in the money for its side; enter >= hold_enter_prob, leave < hold_exit_prob).
In HOLD mode full-exit take-profit and runner TP, the scanner's profit and thesis alerts, max_hold and the expiry buffer are
suppressed (a trim policy's TRIM leg still sells at tp_pct; the remainder is held); the hard stop-loss (bid <= stop, and no bids for stop_no_bid_s) still applies, except that with no bids at all
inside the final settlement-averaging window the trade is simply held. A trade that reaches market close in HOLD mode
settles at 1/0 (exit_reason 'held_to_settlement', no exit fee: the fee model has no settlement fee) and is reconciled to
Kalshi's official result like any other settled trade.
"""

from __future__ import annotations

import logging
import math
import uuid
from dataclasses import dataclass, field
from typing import Callable, Optional

from backend.core.config import Settings
from backend.core.models import ExitAlert, FairValue, KalshiBook, KalshiMarket, PaperTrade, Signal
from backend.pricing.hold import HOLD_SUPPRESSED, hold_confidence, hold_step
from backend.pricing.execution import max_net_gain_pct, plan_entry, stop_loss_bid, take_profit_bid, tick_size, walk_book
from backend.pricing.fees import make_fee_fn

log = logging.getLogger(__name__)


# Scanner exit reasons. Defensive ones close every policy's trade for the signal; profit-type ones do NOT (each
# policy runs its own profit-taking from the live book). Unknown reasons are treated as defensive.
PROFIT_REASONS = frozenset({"take_profit", "target_bid", "btc_target", "edge_lost"})
DEFENSIVE_REASONS = frozenset({"invalidation", "reversal_decay", "orderflow_flip", "max_hold", "expiry", "stop_loss", "breakeven_stop"})
# Soft defensive exits: they only say the ENTRY setup faded. Suppressed while a trade is working (exits.soft_exits_only_when_not_working).
SOFT_REASONS = frozenset({"reversal_decay", "orderflow_flip"})


@dataclass
class ExitPolicy:
    name: str
    tp_pct: float
    trim_fraction: float = 0.0
    runner_tp_pct: Optional[float] = None
    runner_breakeven_stop: bool = False

    @staticmethod
    def from_dict(d: dict) -> "ExitPolicy":
        return ExitPolicy(
            name=str(d["name"]), tp_pct=float(d["tp_pct"]), trim_fraction=float(d.get("trim_fraction") or 0.0),
            runner_tp_pct=(None if d.get("runner_tp_pct") is None else float(d["runner_tp_pct"])),
            runner_breakeven_stop=bool(d.get("runner_breakeven_stop", False)),
        )


def policies_from_settings(settings: Settings) -> list[ExitPolicy]:
    return [ExitPolicy.from_dict(d) for d in settings.paper.exit_policies]


@dataclass
class _Order:
    qty: float
    reason: str
    due: float
    filled: float = 0.0
    defensive: bool = False
    trim: bool = False  # a trailing-triggered sale of the trim fraction (the runner stage follows)


@dataclass
class _Ctx:
    entry_due: float
    ref_ask: float
    created: float
    signal: Optional[Signal] = None
    policy: Optional[ExitPolicy] = None  # None = legacy single trade (exits on any alert)
    strike: Optional[float] = None
    close_ts: Optional[float] = None
    fee_mult: float = 1.0
    price_ranges: Optional[list] = None
    order: Optional[_Order] = None
    exit_filled: float = 0.0  # contracts sold so far (all legs)
    exit_proceeds: float = 0.0
    last_bid: Optional[float] = None
    stage: int = 0  # 0 = full position, 1 = trimmed (runner active)
    runner_tp: Optional[float] = None
    runner_be: Optional[float] = None
    no_bid_since: Optional[float] = None
    hold: bool = False  # currently in HOLD-to-settlement mode
    ever_held: bool = False
    window_s: float = 60.0  # settlement averaging window of this contract
    nobid_hold_logged: bool = False
    cur_bid: Optional[float] = None  # best bid at the latest tick (None = no bid)
    be: Optional[float] = None  # armed breakeven-stop level (after btc_target was reached)
    spread: Optional[float] = None  # best ask - best bid of the contract at the latest tick
    trail_below_since: Optional[float] = None  # first time the bid sat at/below trail_bid (confirm timer)


class PaperTrader:
    def __init__(self, settings: Settings, on_update: Optional[Callable[[PaperTrade], None]] = None) -> None:
        self.settings = settings
        self.on_update = on_update or (lambda t: None)
        self.trades: dict[str, PaperTrade] = {}
        self._ctx: dict[str, _Ctx] = {}
        self._by_signal: dict[str, list[str]] = {}
        self._entry_outcome: dict[str, dict] = {}  # signal id -> shared entry decision (same fill for every policy)
        self._shadow: dict[str, Signal] = {}  # signals already exited by a profit alert but with open policy trades
        self._settle_source = "estimated settlement"

    # ------------------------------------------------------------------ #
    def _emit(self, t: PaperTrade) -> None:
        try:
            self.on_update(t)
        except Exception:  # pragma: no cover
            log.exception("paper on_update failed")

    def on_signal(self, s: Signal, now: float) -> None:
        cfg = self.settings.paper
        if not cfg.enabled or s.id in self._by_signal:
            return
        policies: list[Optional[ExitPolicy]] = list(policies_from_settings(self.settings)) or [None]
        ids: list[str] = []
        for pol in policies:
            t = PaperTrade(
                id=uuid.uuid4().hex, signal_id=s.id, ticker=s.ticker, direction=s.direction,
                setup_type=s.setup_type, opportunity_score=s.opportunity_score, qty=(s.quantity if (cfg.sizing_mode == "dollars" and s.quantity > 0) else cfg.quantity), status="pending",
                policy=pol.name if pol is not None else "default",
            )
            self.trades[t.id] = t
            self._ctx[t.id] = _Ctx(entry_due=now + cfg.execution_delay_ms / 1000.0, ref_ask=s.entry_ask, created=now,
                                   signal=s, policy=pol, strike=s.strike)
            ids.append(t.id)
            self._emit(t)
        self._by_signal[s.id] = ids

    def on_exit_alert(self, a: ExitAlert, now: float) -> None:
        ids = self._by_signal.get(a.signal_id)
        if not ids:
            return
        profit = a.reason in PROFIT_REASONS
        for tid in ids:
            t, c = self.trades[tid], self.ctx_of(tid)
            if c.hold and t.status == "open" and a.reason in HOLD_SUPPRESSED:
                if c.signal is not None:
                    self._shadow[a.signal_id] = c.signal  # keep watching: the alert re-fires once HOLD mode ends
                continue
            if a.reason == "max_hold" and t.status == "open" and self._trailing_above_floor(t, c):
                if c.signal is not None:
                    self._shadow[a.signal_id] = c.signal  # a trailing winner is not cut by the time limit
                continue
            if (a.reason in SOFT_REASONS and t.status == "open" and self.settings.exits.soft_exits_only_when_not_working
                    and self._eval_working(t, c)[0]):
                if c.signal is not None:
                    self._shadow[a.signal_id] = c.signal  # keep watching: only a trade that stopped working can be cut by this
                continue
            if a.reason == "orderflow_flip" and t.status == "open" and not self._flip_loss_ok(t, c):
                if c.signal is not None:
                    self._shadow[a.signal_id] = c.signal  # not losing enough yet: keep watching
                continue
            if c.policy is not None and profit:
                if t.status in ("pending", "open") and c.signal is not None:
                    self._shadow[a.signal_id] = c.signal  # keep watching defensive exits for this signal
                continue  # policy trades manage their own profit-taking
            if t.status == "pending":
                t.status = "not_filled"
                t.note = f"exit alert ({a.reason}) before entry fill"
                self._emit(t)
            elif t.status == "open":
                self._request_exit(t, c, a.reason, now, defensive=True)

    def _eval_working(self, t: PaperTrade, c: _Ctx) -> tuple[bool, bool]:
        """(working, latched) for this policy trade. Latched = btc_target was reached since entry (never un-latches).
        Working = latched OR the best bid nets >= 0 after the exit fee on the trade's REMAINING qty (entry cost incl. entry fee)."""
        if t.trailing and self.settings.exits.trailing_enabled:
            return True, False  # armed at its take-profit = in net profit by construction
        latched = t.working_latched_ts is not None or (c.signal is not None and c.signal.btc_target_hit_ts is not None)
        if latched:
            return True, True
        bid, remaining = c.cur_bid, t.qty - c.exit_filled
        if bid is None or t.entry_price is None or t.qty <= 0 or remaining <= 1e-9:
            return False, False
        cost = t.entry_price + t.entry_fee / t.qty
        fee = make_fee_fn(self.settings.kalshi, c.fee_mult)(bid, remaining) / remaining
        return bid - cost - fee >= -1e-9, False

    def _trailing_above_floor(self, t: PaperTrade, c: _Ctx) -> bool:
        """Armed trailing trade: max_hold and the soft exits are suppressed. Its protection is the floor stop (immediate sale
        one tick below the floor), the hard stop, invalidation, the expiry buffer and HOLD-mode settlement."""
        return self.settings.exits.trailing_enabled and t.trailing

    def _update_working(self, t: PaperTrade, c: _Ctx, now: float, bid: Optional[float]) -> None:
        ex = self.settings.exits
        c.cur_bid = bid
        if not (ex.soft_exits_only_when_not_working or ex.breakeven_stop_after_target):
            return
        working, latched = self._eval_working(t, c)
        if latched and t.working_latched_ts is None:
            t.working_latched_ts = now
            log.info("paper trade %s (%s): btc_target reached, now WORKING (breakeven stop armed)", t.id[:8], t.policy)
        remaining = t.qty - c.exit_filled
        be = None
        if ex.breakeven_stop_after_target and t.working_latched_ts is not None and remaining > 1e-9:
            be = self._levels(t, c, 0.0, remaining)
        if working != t.working or be != t.breakeven_stop_bid:
            t.working, t.breakeven_stop_bid = working, be
            self._emit(t)
        c.be = be

    def ctx_of(self, tid: str) -> _Ctx:
        return self._ctx[tid]

    def forget_signal(self, signal_id: str) -> None:
        """Drop every trace of a signal's (finished) trades. Research tools (backend.research.entry_study) call this after
        harvesting thousands of candidate trades so the per-tick loops stay short; the live engine never needs it."""
        for tid in self._by_signal.pop(signal_id, []):
            self.trades.pop(tid, None)
            self._ctx.pop(tid, None)
        self._entry_outcome.pop(signal_id, None)
        self._shadow.pop(signal_id, None)

    def shadow_signals(self) -> list[Signal]:
        """Signals the scanner no longer tracks (exited on a profit alert) whose policy trades are still open: the
        engine keeps running the DEFENSIVE exit checks for them and forwards any alert to on_exit_alert."""
        for sid in list(self._shadow):
            if not any(self.trades[i].status in ("pending", "open") for i in self._by_signal.get(sid, [])):
                del self._shadow[sid]
        return list(self._shadow.values())

    def _exit_delay_s(self) -> float:
        pc = self.settings.paper
        return (pc.exit_delay_ms if pc.exit_delay_ms is not None else pc.execution_delay_ms) / 1000.0

    def _flip_loss_ok(self, t: PaperTrade, c: _Ctx) -> bool:
        """exits.orderflow_flip_min_loss_pct: the flip may only close a trade whose net P&L (after round-trip fees on the remaining
        qty) is <= -pct of entry cost. No bid or unknown entry = allowed (nothing to measure)."""
        pct = self.settings.exits.orderflow_flip_min_loss_pct
        if pct <= 0:
            return True
        bid, remaining = c.cur_bid, t.qty - c.exit_filled
        if bid is None or t.entry_price is None or t.qty <= 0 or remaining <= 1e-9:
            return True
        cost = t.entry_price + t.entry_fee / t.qty
        fee = make_fee_fn(self.settings.kalshi, c.fee_mult)(bid, remaining) / remaining
        return (bid - cost - fee) / cost <= -pct + 1e-9

    def _request_exit(self, t: PaperTrade, c: _Ctx, reason: str, now: float, defensive: bool) -> None:
        remaining = t.qty - c.exit_filled
        if remaining <= 1e-9 or (c.order is not None and c.order.defensive):
            return
        c.order = _Order(qty=remaining, reason=reason, due=now + self._exit_delay_s(), defensive=defensive)

    def open_trades(self) -> list[PaperTrade]:
        return [t for t in self.trades.values() if t.status in ("pending", "open")]

    def all_trades(self) -> list[PaperTrade]:
        return list(self.trades.values())

    # ------------------------------------------------------------------ #
    def on_tick(
        self,
        now: float,
        book: Optional[KalshiBook],
        market: Optional[KalshiMarket],
        settle_estimate: Optional[float] = None,
        settle_source: str = "estimated settlement",
        fv: Optional[FairValue] = None,
    ) -> None:
        self._settle_source = settle_source
        for tid in list(self.trades):
            t = self.trades[tid]
            c = self._ctx[tid]
            if t.status == "pending":
                self._try_entry(t, c, now, book, market)
            elif t.status == "open":
                self._tick_open(t, c, now, book, market, settle_estimate, fv)

    def _book_for(self, t: PaperTrade, book: Optional[KalshiBook]) -> Optional[KalshiBook]:
        if book is not None and book.valid and book.ticker == t.ticker:
            return book
        return None

    def _try_entry(self, t: PaperTrade, c: _Ctx, now: float, book: Optional[KalshiBook], market: Optional[KalshiMarket]) -> None:
        """The entry fill is decided once per signal (same delay, same book walk) and copied to every policy's trade."""
        if now < c.entry_due:
            return
        cfg = self.settings.paper
        out = self._entry_outcome.get(t.signal_id)
        if out is None:
            out = self._decide_entry(t, c, now, book, market)
            if out is None:
                return
            if out["status"] != "wait":
                self._entry_outcome[t.signal_id] = out
        if out["status"] == "wait":
            if now - c.entry_due > cfg.entry_book_wait_s:
                t.status, t.note = "not_filled", "no valid order book at fill time"
                self._emit(t)
            return
        if out["status"] == "not_filled":
            t.status, t.note = "not_filled", out["note"]
            self._emit(t)
            return
        c.fee_mult = out["fee_mult"]
        if out.get("note"):
            t.note = out["note"]
        t.qty = out["qty"]
        t.status = "open"
        t.entry_ts = out["ts"]
        t.entry_price = out["price"]
        t.entry_fee = out["fee"]
        ex = self.settings.exits
        if ex.stop_loss_enabled and t.entry_price is not None and t.qty > 0:
            t.stop_loss_bid = stop_loss_bid(
                t.entry_price, t.entry_fee / t.qty, t.qty, ex.stop_loss_pct,
                make_fee_fn(self.settings.kalshi, c.fee_mult), market.price_ranges if market is not None and market.ticker == t.ticker else None,
            )
        if market is not None and market.ticker == t.ticker:
            c.close_ts = market.close_ts
            c.strike = market.strike if market.strike is not None else c.strike
            c.price_ranges = market.price_ranges
        self._emit(t)

    def _decide_entry(self, t: PaperTrade, c: _Ctx, now: float, book: Optional[KalshiBook], market: Optional[KalshiMarket]) -> Optional[dict]:
        cfg = self.settings.paper
        b = self._book_for(t, book)
        if b is None:
            return {"status": "wait"}
        mult = market.fee_multiplier if market is not None and market.ticker == t.ticker else 1.0
        asks = b.asks(t.direction)
        if not asks:
            return {"status": "not_filled", "note": "no asks available"}
        best = min(p for p, _ in asks)
        if best > c.ref_ask + cfg.max_entry_slippage + 1e-9:
            return {"status": "not_filled", "note": f"best ask {best:.3f} > signal ask {c.ref_ask:.3f} + max slippage {cfg.max_entry_slippage:.3f}"}
        fee_fn = make_fee_fn(self.settings.kalshi, mult)
        # one sizing decision per signal (N from the fill-time book in dollars mode); every policy copies it
        plan = plan_entry(asks, t.direction, cfg, cfg.quantity, fee_fn)
        est = plan.est
        if est is None or est.filled_qty <= 0 or (not est.fully_filled and not cfg.allow_partial):
            return {"status": "not_filled", "note": "insufficient ask depth" if (est is not None and est.filled_qty > 0) else "no fill"}
        note = "" if est.fully_filled else f"partial entry fill {est.filled_qty:.0f}/{plan.qty:.0f}"
        if plan.budget is not None:
            note = (note + "; " if note else "") + f"${plan.budget:.2f} sizing: {est.filled_qty:.0f} contracts"
        return {"status": "open", "qty": est.filled_qty if not est.fully_filled else plan.qty, "price": est.avg_price,
                "fee": est.fee, "ts": now, "note": note, "fee_mult": mult}

    # ------------------------------------------------------------------ #
    def _levels(self, t: PaperTrade, c: _Ctx, pct: float, qty: float) -> float:
        """Bid at which selling `qty` contracts nets `pct` of entry cost per contract after the order's own fee."""
        assert t.entry_price is not None
        fee_fn = make_fee_fn(self.settings.kalshi, c.fee_mult)
        return take_profit_bid(t.entry_price, t.entry_fee / t.qty, qty, pct, fee_fn, c.price_ranges)

    def _headroom_cap_pct(self, t: PaperTrade, c: _Ctx, qty: float) -> float:
        """Net-gain ceiling for the trailing arm level and the policy TP-floor lift: trail_arm_headroom_frac of the best
        achievable net gain (sell at 0.99 after round-trip fees on `qty`), never below trail_arm_min_pct. A 0.78 entry can
        net at most ~+25%, so a fixed +25% arm (a bid above 0.99) would never trigger."""
        ex = self.settings.exits
        assert t.entry_price is not None
        mx = max_net_gain_pct(t.entry_price, t.entry_fee / t.qty, qty, make_fee_fn(self.settings.kalshi, c.fee_mult))
        return max(ex.trail_arm_min_pct, ex.trail_arm_headroom_frac * mx)

    def _trim_qty(self, t: PaperTrade, pol: ExitPolicy) -> float:
        """Trim leg = floor(N x trim_fraction), at least 1 when N >= 2; the rest is the runner. With N == 1 there is
        nothing to split, so a trim policy behaves as a full exit at its trim TP (tp_pct)."""
        if pol.trim_fraction <= 0 or t.qty < 2:
            return 0.0
        q = max(1, math.floor(t.qty * pol.trim_fraction + 1e-9))
        return float(q) if q < t.qty else 0.0

    def _policy_rules(self, t: PaperTrade, c: _Ctx, now: float, bid: float) -> None:
        pol = c.policy
        if pol is None or c.order is not None:
            return
        remaining = t.qty - c.exit_filled
        if remaining <= 1e-9:
            return
        if self.settings.exits.trailing_enabled:
            self._trail_rules(t, c, pol, now, bid, remaining)
            return
        if c.hold:
            # HOLD mode: the TRIM leg still sells at tp_pct; the remainder (runner / whole position) gets no profit-taking and
            # runs to settlement. The runner's breakeven stop is a protective stop, so it stays.
            if c.stage == 0:
                trim = self._trim_qty(t, pol)
                if trim > 0 and bid >= self._levels(t, c, pol.tp_pct, trim) - 1e-9:
                    c.order = _Order(trim, "take_profit_trim", now + self._exit_delay_s())
            if c.stage == 1:
                if c.runner_be is None and pol.runner_breakeven_stop:
                    c.runner_be = self._levels(t, c, 0.0, remaining)
                if c.runner_be is not None and bid <= max(c.runner_be, t.stop_loss_bid or 0.0) + 1e-9:
                    c.order = _Order(remaining, "breakeven_stop", now + self._exit_delay_s())
            return
        if c.stage == 0:
            trim = self._trim_qty(t, pol)
            if trim > 0:
                if bid >= self._levels(t, c, pol.tp_pct, trim) - 1e-9:
                    c.order = _Order(trim, "take_profit_trim", now + self._exit_delay_s())
            elif bid >= self._levels(t, c, pol.tp_pct, remaining) - 1e-9:
                c.order = _Order(remaining, "take_profit", now + self._exit_delay_s())
        else:
            if c.runner_tp is None and pol.runner_tp_pct is not None:
                c.runner_tp = self._levels(t, c, pol.runner_tp_pct, remaining)
            if c.runner_be is None and pol.runner_breakeven_stop:
                c.runner_be = self._levels(t, c, 0.0, remaining)
            delay = self._exit_delay_s()
            if c.runner_tp is not None and bid >= c.runner_tp - 1e-9:
                c.order = _Order(remaining, "take_profit_runner", now + delay)
            elif c.runner_be is not None and bid <= max(c.runner_be, t.stop_loss_bid or 0.0) + 1e-9:
                # tighter of breakeven and hard stop applies to the runner
                c.order = _Order(remaining, "breakeven_stop", now + delay)

    def _trail_rules(self, t: PaperTrade, c: _Ctx, pol: ExitPolicy, now: float, bid: float, remaining: float) -> None:
        """Trailing take-profit (exits.trailing_*). tp_pct only ARMS the trail; the sale happens when the bid gives back part of
        the gain since entry (see ExitCfg). Trim policies sell the trim fraction at the trigger, then the runner keeps trailing."""
        ex = self.settings.exits
        delay = self._exit_delay_s()
        runner = c.stage == 1
        trim = 0.0 if runner else self._trim_qty(t, pol)
        sell_qty = trim if trim > 0 else remaining
        if runner:
            be = self._levels(t, c, 0.0, remaining)
            c.runner_be = be
            if pol.runner_breakeven_stop and bid <= max(be, t.stop_loss_bid or 0.0) + 1e-9:
                c.order = _Order(remaining, "breakeven_stop", now + delay)  # tighter of breakeven and hard stop
                return
            floor = be
            if pol.runner_tp_pct is not None:
                rtp = self._levels(t, c, min(pol.runner_tp_pct, self._headroom_cap_pct(t, c, remaining)), remaining)
                c.runner_tp = rtp
                if (t.peak_bid or 0.0) >= rtp - 1e-9:
                    floor = max(floor, rtp)  # the runner TP level was reached: it is now the floor
            if not t.trailing:  # trimmed under fixed rules earlier (e.g. flag switched): start trailing now
                t.trailing, t.trailing_armed_ts = True, now
            pct = ex.runner_giveback_pct_of_gain
        else:
            # arm as soon as the trade is profitable: net >= effective arm pct of entry cost after round-trip fees on the remaining
            # qty. effective = min(trail_arm_pct, headroom_frac x best achievable net gain), never below trail_arm_min_pct
            cap_pct = self._headroom_cap_pct(t, c, remaining)
            if not t.trailing:
                arm_pct = min(ex.trail_arm_pct, cap_pct)
                if bid < self._levels(t, c, arm_pct, remaining) - 1e-9:
                    return
                t.trailing, t.trailing_armed_ts = True, now
                log.info("paper trade %s (%s): net >= +%.1f%% at bid %.3f -> trailing armed", t.id[:8], t.policy, arm_pct * 100, bid)
                self._emit(t)
            # floor: breakeven until the policy's TP level was reached, then that TP bid (locks the profit); never lowered
            floor = self._levels(t, c, 0.0, remaining)
            tp = self._levels(t, c, min(pol.tp_pct, self._headroom_cap_pct(t, c, sell_qty)), sell_qty)
            if (t.peak_bid or 0.0) >= tp - 1e-9:
                floor = max(floor, tp)
            floor = max(floor, t.trail_floor_bid or 0.0)
            pct = ex.trail_giveback_pct_of_gain
        peak = max(t.peak_bid or bid, bid)
        tk = tick_size(peak, c.price_ranges)
        giveback = max(pct * (peak - (t.entry_price or 0.0)), ex.trail_min_ticks * tk, c.spread or 0.0)
        raw = peak - giveback
        rk = tick_size(raw, c.price_ranges)
        trail = max(floor, round(math.ceil(raw / rk - 1e-9) * rk, 6))
        if trail != t.trail_bid or floor != t.trail_floor_bid:
            t.trail_bid, t.trail_floor_bid = trail, floor
            self._emit(t)
        if c.hold:
            c.trail_below_since = None  # HOLD mode pauses trailing sales (peak keeps updating; trailing resumes after HOLD)
            return
        if bid > trail + 1e-9:
            c.trail_below_since = None
            return
        if c.trail_below_since is None:
            c.trail_below_since = now
        immediate = bid <= floor - tick_size(floor, c.price_ranges) + 1e-9
        if immediate or now - c.trail_below_since >= ex.trail_confirm_s - 1e-9:
            c.order = _Order(sell_qty, "trailing_take_profit", now + delay, trim=trim > 0)
            c.trail_below_since = None

    def _own_stop(self, t: PaperTrade, c: _Ctx, now: float, bid: Optional[float], have_book: bool) -> None:
        """Per-trade defensive checks that do not depend on the scanner tracking the signal: hard stop-loss (price or no
        bids), and (policy trades) the expiry buffer so no trade is carried into settlement."""
        ex = self.settings.exits
        if c.order is not None and c.order.defensive:
            return
        if c.ever_held and not c.hold and c.signal is not None and now - c.signal.ts >= c.signal.max_hold_s and not self._trailing_above_floor(t, c):
            # the scanner's max_hold alert was suppressed during HOLD mode: it is due as soon as HOLD ends
            self._request_exit(t, c, "max_hold", now, defensive=True)
            return
        if not c.hold and ex.expiry_buffer_s > 0 and c.close_ts is not None and c.close_ts - now < ex.expiry_buffer_s:
            self._request_exit(t, c, "expiry", now, defensive=True)
            return
        if not ex.stop_loss_enabled:
            self._breakeven_stop(t, c, now, bid)
            return
        if bid is None:
            if c.no_bid_since is None:
                c.no_bid_since = now
            if now - c.no_bid_since >= ex.stop_no_bid_s - 1e-9:
                if c.hold and c.close_ts is not None and c.close_ts - now <= c.window_s:
                    # nothing to sell into inside the final averaging window: hold to settlement
                    if not c.nobid_hold_logged:
                        c.nobid_hold_logged = True
                        t.note = (t.note + "; " if t.note else "") + "no bids in final settlement window: held to settlement"
                        log.info("paper trade %s: no bids in final settlement window (HOLD mode): holding to settlement", t.id[:8])
                    return
                self._request_exit(t, c, "stop_loss", now, defensive=True)
                t.note = (t.note + "; " if t.note else "") + "stop loss: no bids"
            return
        c.no_bid_since = None
        stop = t.stop_loss_bid
        if stop is not None and bid <= stop + 1e-9:
            self._request_exit(t, c, "stop_loss", now, defensive=True)
            return
        self._breakeven_stop(t, c, now, bid)

    def _breakeven_stop(self, t: PaperTrade, c: _Ctx, now: float, bid: Optional[float]) -> None:
        """After btc_target was reached: sell the remaining qty when the bid falls back to breakeven (net >= 0 after fees).
        The hard stop sits lower, so this is the tighter stop; not used in HOLD mode (hold-to-settle only keeps the hard stop)."""
        if c.be is not None and bid is not None and not c.hold and bid <= c.be + 1e-9:
            self._request_exit(t, c, "breakeven_stop", now, defensive=True)

    def _update_hold(self, t: PaperTrade, c: _Ctx, now: float, bid: Optional[float], market: Optional[KalshiMarket], fv: Optional[FairValue]) -> None:
        """Advance this trade's HOLD mode (hysteresis on the confidence of finishing in the money)."""
        ex = self.settings.exits
        if not ex.hold_to_settle_enabled and not c.hold:
            return
        conf = hold_confidence(fv, t.direction, ex.hold_use_band_low) if (fv is not None and market is not None and market.ticker == t.ticker) else None
        if conf is not None:
            t.hold_confidence = conf
        new = hold_step(c.hold, conf, ex) if ex.hold_to_settle_enabled else False
        if new and not c.hold:
            if c.order is not None and c.order.reason in ("stop_loss", "breakeven_stop") and c.order.filled <= 0:
                return  # a stop already triggered: do not override it
            if ex.hold_min_bid_check and (bid is None or (ex.stop_loss_enabled and t.stop_loss_bid is not None and bid <= t.stop_loss_bid + 1e-9)):
                return
        if new == c.hold:
            return
        c.hold = new
        if new:
            c.ever_held = True
            t.held_to_settle = True
            t.hold_entered_ts = now
            t.hold_confidence_at_entry = conf
            t.hold_exited_ts = None
            if c.order is not None and c.order.filled <= 0 and c.order.reason not in ("stop_loss", "breakeven_stop", "take_profit_trim") and not c.order.trim:
                c.order = None  # cancel a queued profit / defensive sell: we now hold (a queued trim still executes)
            t.note = (t.note + "; " if t.note else "") + f"HOLD to settlement at {conf * 100:.0f}% confidence"
            log.info("paper trade %s (%s): HOLD to settlement started, confidence %.1f%%", t.id[:8], t.policy, conf * 100)
        else:
            t.held_to_settle = False
            t.hold_exited_ts = now
            t.note = (t.note + "; " if t.note else "") + "HOLD ended: " + (f"confidence {conf * 100:.0f}% < {ex.hold_exit_prob * 100:.0f}%" if conf is not None else "no fair value")
            log.info("paper trade %s (%s): HOLD ended", t.id[:8], t.policy)
        self._emit(t)

    def _tick_open(self, t: PaperTrade, c: _Ctx, now: float, book: Optional[KalshiBook], market: Optional[KalshiMarket], settle_estimate: Optional[float], fv: Optional[FairValue] = None) -> None:
        assert t.entry_price is not None
        if market is not None and market.ticker == t.ticker:
            c.close_ts = market.close_ts
            if market.strike is not None:
                c.strike = market.strike
            c.fee_mult = market.fee_multiplier
            c.price_ranges = market.price_ranges
            c.window_s = float(market.settlement_window_s or 60)
        b = self._book_for(t, book)
        bid = b.best_bid(t.direction) if b is not None else None
        c.spread = None
        if bid is not None:
            c.last_bid = bid
            t.peak_bid = bid if t.peak_bid is None else max(t.peak_bid, bid)
            ask = b.best_ask(t.direction) if b is not None else None
            c.spread = max(0.0, ask - bid) if ask is not None else None
            ex = bid - t.entry_price
            t.mfe = max(t.mfe, ex)
            t.mae = min(t.mae, ex)
            cost = t.entry_price + t.entry_fee / t.qty
            if cost > 0:
                fee = make_fee_fn(self.settings.kalshi, c.fee_mult)(bid, t.qty) / t.qty
                gain = (bid - cost - fee) / cost
                if t.peak_gain_pct is None or gain > t.peak_gain_pct:
                    t.peak_gain_pct = gain
        # market closed -> settle
        if c.close_ts is not None and now >= c.close_ts:
            self._settle(t, c, now, settle_estimate)
            return
        self._update_hold(t, c, now, bid, market, fv)
        self._update_working(t, c, now, bid)
        self._own_stop(t, c, now, bid, b is not None)
        if bid is not None:
            self._policy_rules(t, c, now, bid)
        # scheduled sell order (profit-taking leg or defensive exit)
        o = c.order
        if o is not None and now >= o.due and b is not None:
            est = walk_book(b.bids(t.direction), o.qty - o.filled, "sell", t.direction, None)
            if est.filled_qty > 0 and est.avg_price is not None:
                fee = make_fee_fn(self.settings.kalshi, c.fee_mult)(est.avg_price, est.filled_qty)
                t.exit_fee += fee
                o.filled += est.filled_qty
                c.exit_filled += est.filled_qty
                c.exit_proceeds += est.filled_qty * est.avg_price
                t.exits.append({"ts": now, "qty": est.filled_qty, "avg_price": est.avg_price, "fee": fee, "reason": o.reason})
                if o.reason == "trailing_take_profit" and t.peak_bid is not None and t.entry_price is not None and t.peak_bid > t.entry_price:
                    gave = (t.peak_bid - est.avg_price) / (t.peak_bid - t.entry_price)
                    t.note = (t.note + "; " if t.note else "") + f"trailing take-profit: peak {t.peak_bid * 100:.0f}c -> sold {est.avg_price * 100:.0f}c (gave back {gave * 100:.0f}% of gain)"
                if c.exit_filled >= t.qty - 1e-9:
                    t.exit_price = c.exit_proceeds / c.exit_filled
                    t.exit_ts = now
                    t.exit_reason = o.reason
                    c.order = None
                    self._close(t, now)
                elif o.filled >= o.qty - 1e-9:
                    c.order = None
                    if o.reason == "take_profit_trim" or o.trim:
                        c.stage = 1
                        c.trail_below_since = None
                    t.note = (t.note + "; " if t.note else "") + f"{o.reason}: sold {c.exit_filled:.0f}/{t.qty:.0f}"
                    self._emit(t)
                else:
                    t.note = (t.note + "; " if t.note else "") + f"partial exit {c.exit_filled:.0f}/{t.qty:.0f}"
                    self._emit(t)

    def _settle(self, t: PaperTrade, c: _Ctx, now: float, settle_estimate: Optional[float]) -> None:
        remaining = t.qty - c.exit_filled
        if settle_estimate is not None and c.strike is not None:
            win = settle_estimate >= c.strike if t.direction == "UP" else settle_estimate < c.strike
            val, how = (1.0 if win else 0.0), f"{self._settle_source} {settle_estimate:,.2f} vs strike {c.strike:,.2f}"
        elif c.close_ts is not None and now - c.close_ts >= self.settings.paper.settle_wait_s:
            val = 1.0 if (c.last_bid or 0.0) >= 0.5 else 0.0
            how = "no settlement estimate; inferred from last bid"
        else:
            return  # wait for an estimate
        c.exit_proceeds += remaining * val
        c.exit_filled = t.qty
        c.order = None
        reason = "held_to_settlement" if c.hold else ("settled_no_exit" if self.settings.exits.expiry_buffer_s > 0 else "expiry_settlement")
        t.exits.append({"ts": now, "qty": remaining, "avg_price": val, "fee": 0.0, "reason": reason})
        t.exit_price = c.exit_proceeds / t.qty
        t.exit_ts = now
        t.exit_reason = reason
        warn = " (NO EXIT before expiry: could not sell into the book)" if reason == "settled_no_exit" else ""
        held = "HELD to settlement; " if reason == "held_to_settlement" else ""
        t.note = (t.note + "; " if t.note else "") + f"{held}SETTLED at expiry ({how}); no exit fee{warn}"
        if reason == "settled_no_exit":
            log.warning("paper trade %s held into settlement without an exit (no bids)", t.id)
        self._close(t, now)

    def reconcile(self, ticker: str, result: str, expiration_value: Optional[float] = None) -> int:
        """Kalshi reported the official `result` ("yes"/"no") for `ticker`: confirm or correct trades that were settled from
        our own settlement value. Returns the number of corrected trades."""
        if result not in ("yes", "no"):
            return 0
        fixed = 0
        for t in self.trades.values():
            if t.ticker != ticker or t.status != "closed" or t.exit_reason not in ("expiry_settlement", "settled_no_exit", "held_to_settlement") or t.entry_price is None:
                continue
            if "RECONCILED" in (t.note or ""):
                continue
            leg = t.exits[-1] if t.exits else {"qty": t.qty, "avg_price": t.exit_price if t.exit_price is not None else -1.0, "reason": t.exit_reason}
            if leg.get("reason") != t.exit_reason or min(abs(leg["avg_price"]), abs(leg["avg_price"] - 1.0)) > 1e-9:
                continue  # last leg is not a clean settlement leg: leave as is
            had_exits = bool(t.exits)
            won = (result == "yes") == (t.direction == "UP")
            val = 1.0 if won else 0.0
            ev = f" (expiration_value {expiration_value:,.2f})" if expiration_value is not None else ""
            if abs(leg["avg_price"] - val) > 1e-9:
                earlier = sum(e["qty"] * e["avg_price"] for e in t.exits[:-1])  # trim leg(s) sold before settlement stay as they were
                if had_exits:
                    leg["avg_price"] = val
                t.exit_price = (earlier + leg["qty"] * val) / t.qty
                t.pnl = (t.exit_price - t.entry_price) * t.qty - t.entry_fee - t.exit_fee
                t.note = (t.note + "; " if t.note else "") + f"RECONCILED: Kalshi official result {result.upper()}{ev} differed from our settlement; corrected"
                fixed += 1
                log.warning("paper trade %s corrected to official result %s", t.id, result)
            else:
                t.note = (t.note + "; " if t.note else "") + f"RECONCILED: confirmed by Kalshi official result {result.upper()}{ev}"
            self._emit(t)
        return fixed

    def _close(self, t: PaperTrade, now: float) -> None:
        assert t.entry_price is not None and t.exit_price is not None
        t.pnl = (t.exit_price - t.entry_price) * t.qty - t.entry_fee - t.exit_fee
        t.hold_s = (t.exit_ts or now) - (t.entry_ts or now)
        t.status = "closed"
        self._emit(t)
