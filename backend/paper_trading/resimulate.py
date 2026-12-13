"""Re-simulate STORED signals' paper trades with the CURRENT settings (sizing, exit policies, stop-loss, hold-to-settle).

    python -m backend.paper_trading.resimulate --db PATH.sqlite --data data/raw [--since ISO] [--dry-run] [--warmup-s 900]

For every stored signal (created at/after --since) the recorded raw events from `signal.ts - warmup` to the market's close
(+ a short tail) are replayed through a fresh engine whose scanner cannot emit new signals; the stored signal itself is
injected at its original time (its entry gates are NOT re-run). Its size N, take-profit bid and stop bid are recomputed
from the recorded book at that moment under the current sizing rule and written back to the signal; the paper trader then
re-creates one trade per exit policy. In ONE transaction per signal the old paper trades are deleted and the new ones
inserted. --dry-run prints the old-vs-new table and changes nothing. Re-running gives the same result (idempotent).
NEVER point it at the live DB while the app is running (stop the app and back the file up first).
"""

from __future__ import annotations

import argparse
import dataclasses
import logging
import sys
from typing import Optional

from backend.api.engine import Engine
from backend.core.clock import SimClock
from backend.core.config import Settings, load_settings
from backend.core.logging_setup import setup_logging
from backend.core.models import PaperTrade, Signal
from backend.ingestion.hub import MarketDataHub
from backend.paper_trading.replay import TAIL_S, parse_ts
from backend.pricing.execution import plan_entry, stop_loss_bid, take_profit_bid
from backend.pricing.fees import make_fee_fn
from backend.storage.parquet_recorder import iter_raw_events
from backend.storage.sqlite_store import SqliteStore

log = logging.getLogger(__name__)

SETTLE_REASONS = ("expiry_settlement", "settled_no_exit", "held_to_settlement")
MAX_SPAN_S = 1800.0  # a 15-minute market never outlives this after the signal


def _no_new_signals(settings: Settings) -> Settings:
    return settings.merged({"scanner": {"min_opportunity_score": 1e9, "min_reversal_score": 1e9}})


def resize_signal(sig: Signal, hub: MarketDataHub, settings: Settings) -> bool:
    """Recompute quantity / budget / stake / take-profit bid / stop bid of `sig` from the current recorded book."""
    market, book = hub.market, hub.kalshi_book
    if market is None or market.ticker != sig.ticker or book is None or not book.valid:
        return False
    fee_fn = make_fee_fn(settings.kalshi, market.fee_multiplier)
    plan = plan_entry(book.asks(sig.direction), sig.direction, settings.paper, settings.scanner.contracts_per_trade, fee_fn)
    est = plan.est
    if est is None or est.avg_price is None or est.filled_qty <= 0:
        return False
    qty = est.filled_qty
    fee_pc = est.fee / qty
    sig.quantity, sig.budget = plan.qty, plan.budget
    sig.stake = est.avg_price * qty + est.fee
    ex = settings.exits
    if ex.take_profit_enabled:
        sig.take_profit_bid = take_profit_bid(est.avg_price, fee_pc, qty, ex.take_profit_pct, fee_fn, market.price_ranges)
        sig.take_profit_pct = ex.take_profit_pct
    if ex.stop_loss_enabled:
        sig.stop_loss_bid = stop_loss_bid(est.avg_price, fee_pc, qty, ex.stop_loss_pct, fee_fn, market.price_ranges)
        sig.stop_loss_pct = ex.stop_loss_pct
    if sig.projected_exit_bid is not None and sig.take_profit_bid is not None:
        sig.effective_exit_bid = min(sig.projected_exit_bid, sig.take_profit_bid)
    return True


def resimulate_signal(
    settings: Settings, sig: Signal, data_dir: str, warmup_s: float = 900.0,
) -> tuple[Optional[Signal], list[PaperTrade], str]:
    """(updated signal, new paper trades, message). Signal None = nothing could be simulated (message says why)."""
    st = _no_new_signals(settings)
    clock = SimClock(0.0)
    hub = MarketDataHub(st, clock=clock)
    engine = Engine(st, clock=clock, store=None, hub=hub, build_state=False, publish=False)
    engine.warmup_until = 0.0
    tick_s = st.app.engine_tick_ms / 1000.0
    new = dataclasses.replace(sig, status="active", exit_reason=None, exit_ts=None, hold_active=False, hold_since=None, hold_confidence=None)
    state = {"injected": False, "close": None, "done": False}
    n_events = 0

    def trades_of() -> list[PaperTrade]:
        return [t for t in engine.paper.all_trades() if t.signal_id == sig.id]

    def do_tick(t: float) -> None:
        clock.set(t)
        if not state["injected"] and t >= sig.ts:
            if resize_signal(new, hub, st):
                m = hub.market
                state["close"] = m.close_ts if m is not None else None
                engine.scanner._active[new.id] = new
                engine.scanner._ticker = new.ticker
                engine.signals[new.id] = new
                engine.paper.on_signal(new, sig.ts)
                state["injected"] = True
            elif t > sig.ts + 60.0:
                state["done"] = True  # no usable book at the signal time
                return
        engine.tick(t)
        if state["injected"]:
            trs = trades_of()
            if trs and all(x.status in ("closed", "not_filled") for x in trs):
                close = state["close"]
                settled = any(x.exit_reason in SETTLE_REASONS for x in trs)
                if not settled or close is None or t >= close + TAIL_S:
                    state["done"] = True
            elif state["close"] is not None and t > state["close"] + 5 * TAIL_S:
                state["done"] = True

    nxt: Optional[float] = None
    last_ts = 0.0
    for ts, kind, payload in iter_raw_events(data_dir, sig.ts - warmup_s, sig.ts + MAX_SPAN_S):
        if nxt is None:
            nxt = ts
        while nxt <= ts and not state["done"]:
            do_tick(nxt)
            nxt += tick_s
        if state["done"]:
            break
        clock.set(ts)
        try:
            hub.apply_raw_event(kind, payload)
        except Exception:  # noqa: BLE001
            log.exception("could not apply recorded %s event", kind)
        n_events += 1
        last_ts = ts
    if nxt is not None and not state["done"]:
        while nxt <= last_ts + TAIL_S + 5 * TAIL_S and not state["done"]:
            do_tick(nxt)
            nxt += tick_s
    if n_events == 0:
        return None, [], "no recorded events in range"
    if not state["injected"]:
        return None, [], "no recorded order book for the signal's market at signal time"
    # anything still open when the recording ends is left as is (reported by status)
    return new, trades_of(), "ok"


# --------------------------------------------------------------------------- output
def _f(x: Optional[float], nd: int = 3) -> str:
    return "-" if x is None else f"{x:.{nd}f}"


def trade_row(t: Optional[PaperTrade]) -> list[str]:
    if t is None:
        return ["-"] * 6
    return [f"{t.qty:g}", _f(t.entry_price), _f(t.exit_price), (t.exit_reason or t.status), _f(t.pnl, 3), t.status]


def compare_table(sig: Signal, old: list[PaperTrade], new: list[PaperTrade]) -> str:
    pols = []
    for t in list(old) + list(new):
        if t.policy not in pols:
            pols.append(t.policy)
    hdr = ["policy", "qty", "entry", "exit", "reason", "pnl$", "status", "||", "qty", "entry", "exit", "reason", "pnl$", "status"]
    rows = [hdr]
    for p in pols:
        o = next((t for t in old if t.policy == p), None)
        n = next((t for t in new if t.policy == p), None)
        rows.append([p] + trade_row(o) + ["||"] + trade_row(n))
    w = [max(len(r[i]) for r in rows) for i in range(len(hdr))]
    lines = ["  ".join(c.ljust(w[i]) for i, c in enumerate(r)) for r in rows]
    lines.insert(1, "  ".join("-" * x for x in w))
    return "\n".join(lines)


def run(db: str, data: str, since: Optional[float], dry_run: bool, settings: Settings, warmup_s: float = 900.0) -> dict:
    store = SqliteStore(db)
    summary = {"signals": 0, "replaced": 0, "skipped": 0, "old_pnl": 0.0, "new_pnl": 0.0}
    try:
        sigs = sorted((s for s in store.list_signals(limit=1_000_000) if since is None or s.ts >= since), key=lambda s: s.ts)
        all_trades = store.list_paper_trades()
        for sig in sigs:
            summary["signals"] += 1
            old = [t for t in all_trades if t.signal_id == sig.id]
            when = parse_iso(sig.ts)
            print(f"\n=== signal {sig.id[:8]} {sig.direction} {sig.ticker} @ {when}  ask {sig.entry_ask:.3f}  (stored qty {sig.quantity:g}) ===")
            new_sig, new, msg = resimulate_signal(settings, sig, data, warmup_s)
            if new_sig is None:
                print(f"SKIPPED (old trades kept): {msg}")
                summary["skipped"] += 1
                continue
            print(f"new size: {new_sig.quantity:g} contracts, budget {_f(new_sig.budget, 2)}, stake {_f(new_sig.stake, 2)}, "
                  f"TP bid {_f(new_sig.take_profit_bid)}, stop bid {_f(new_sig.stop_loss_bid)}")
            print("old (left) vs new (right):")
            print(compare_table(sig, old, new))
            summary["old_pnl"] += sum(t.pnl or 0.0 for t in old)
            summary["new_pnl"] += sum(t.pnl or 0.0 for t in new)
            if not dry_run:
                store.replace_signal_trades(new_sig, new)
                summary["replaced"] += 1
    finally:
        store.close()
    print(f"\n{summary['signals']} signals, {summary['replaced']} replaced, {summary['skipped']} skipped; "
          f"net pnl old ${summary['old_pnl']:.2f} -> new ${summary['new_pnl']:.2f}" + ("  [dry run: nothing written]" if dry_run else ""))
    return summary


def parse_iso(ts: float) -> str:
    from datetime import datetime, timezone
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%SZ")


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Re-simulate stored signals' paper trades with the current settings")
    ap.add_argument("--db", required=True, help="SQLite file (stop the app and back it up before pointing this at the live DB)")
    ap.add_argument("--data", default="data/raw", help="raw-event directory")
    ap.add_argument("--since", help="only signals at/after this ISO time (UTC if naive) or epoch seconds")
    ap.add_argument("--dry-run", action="store_true", help="print old vs new, change nothing")
    ap.add_argument("--warmup-s", type=float, default=900.0, help="seconds of events before the signal used to warm up books / fair value")
    ap.add_argument("--config", help="settings YAML (default config/settings.yaml)")
    ap.add_argument("--log-level", default="WARNING")
    args = ap.parse_args(argv)
    setup_logging(args.log_level, False)
    settings = load_settings(args.config)
    run(args.db, args.data, parse_ts(args.since) if args.since else None, args.dry_run, settings, args.warmup_s)
    return 0


if __name__ == "__main__":
    sys.exit(main())
