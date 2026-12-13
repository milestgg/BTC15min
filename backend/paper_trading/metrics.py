"""Paper-trading performance metrics."""

from __future__ import annotations

from typing import Optional

from backend.core.models import PaperTrade

BUCKETS = [("<75", -1e9, 75.0), ("75-80", 75.0, 80.0), ("80-85", 80.0, 85.0), ("85-90", 85.0, 90.0), ("90-100", 90.0, 1e9)]


def loss_pct(t: PaperTrade) -> float:
    """Net loss of a closed trade as a fraction of its entry cost (entry price x qty + entry fee); 0 if it did not lose."""
    cost = (t.entry_price or 0.0) * t.qty + t.entry_fee
    if cost <= 0 or t.pnl is None or t.pnl >= 0:
        return 0.0
    return -t.pnl / cost


def stake_of(t: PaperTrade) -> float:
    """Entry cost of a trade in dollars: entry fills + entry fee."""
    return (t.entry_price or 0.0) * t.qty + t.entry_fee


def was_stopped(t: PaperTrade) -> bool:
    return t.exit_reason == "stop_loss" or any(e.get("reason") == "stop_loss" for e in (t.exits or []))


def was_held(t: PaperTrade) -> bool:
    """Trade ran to settlement in HOLD mode (exit_reason held_to_settlement)."""
    return t.exit_reason == "held_to_settlement"


def _group(trs: list[PaperTrade]) -> dict:
    pnls = [t.pnl or 0.0 for t in trs]
    wins = sum(1 for p in pnls if p > 0)
    return {"trades": len(trs), "wins": wins, "win_rate": (wins / len(trs)) if trs else None, "net_pnl": sum(pnls)}


def compute_metrics(trades: list[PaperTrade], signals_total: int) -> dict:
    closed = sorted((t for t in trades if t.status == "closed" and t.pnl is not None), key=lambda t: (t.exit_ts or 0.0))
    pnls = [t.pnl or 0.0 for t in closed]
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p < 0]
    gross_win, gross_loss = sum(wins), -sum(losses)
    pf: Optional[float] = (gross_win / gross_loss) if gross_loss > 0 else None
    cum = peak = max_dd = 0.0
    for p in pnls:
        cum += p
        peak = max(peak, cum)
        max_dd = max(max_dd, peak - cum)
    n = len(closed)
    by_setup: dict[str, dict] = {}
    for st in sorted({t.setup_type for t in closed}):
        by_setup[st] = _group([t for t in closed if t.setup_type == st])
    by_bucket = {name: _group([t for t in closed if lo <= t.opportunity_score < hi]) for name, lo, hi in BUCKETS}
    holds = [t.hold_s for t in closed if t.hold_s is not None]
    held = [t for t in closed if was_held(t)]
    stakes = [stake_of(t) for t in closed]
    total_stake = sum(stakes)
    return {
        "avg_stake": (total_stake / n) if n else None,
        "total_stake": total_stake,
        "return_on_stake": (sum(pnls) / total_stake) if total_stake > 0 else None,
        "held_count": len(held),
        "held_wins": sum(1 for t in held if (t.pnl or 0.0) > 0),
        "held_losses": sum(1 for t in held if (t.pnl or 0.0) <= 0),
        "held_net_pnl": sum(t.pnl or 0.0 for t in held),
        "total_signals": signals_total,
        "executable_trades": n,
        "not_filled": sum(1 for t in trades if t.status == "not_filled"),
        "open_trades": sum(1 for t in trades if t.status in ("pending", "open")),
        "wins": len(wins),
        "losses": len(losses),
        "win_rate": (len(wins) / n) if n else None,
        "net_pnl": sum(pnls),
        "avg_pnl": (sum(pnls) / n) if n else None,
        "avg_profit": (gross_win / len(wins)) if wins else None,
        "avg_loss": (sum(losses) / len(losses)) if losses else None,
        "gross_profit": gross_win,
        "gross_loss": gross_loss,
        "profit_factor": pf,
        "max_drawdown": max_dd,
        "avg_hold_s": (sum(holds) / len(holds)) if holds else None,
        "avg_mfe": (sum(t.mfe for t in closed) / n) if n else None,
        "avg_mae": (sum(t.mae for t in closed) / n) if n else None,
        "max_loss_pct": max((loss_pct(t) for t in closed), default=0.0),
        "stopped_out": sum(1 for t in closed if was_stopped(t)),
        "fees_paid": sum(t.entry_fee + t.exit_fee for t in closed),
        "by_setup_type": by_setup,
        "by_score_bucket": by_bucket,
    }


PEAK_LEVELS = (0.40, 0.60, 0.80, 1.00)


def prim_trades(trades: list[PaperTrade], primary: str) -> list[PaperTrade]:
    """Trades of the primary policy; legacy rows (policy "default", recorded before policies existed) are included."""
    return [t for t in trades if t.policy in (primary, "default")]


def compute_by_policy(trades: list[PaperTrade], signals_total: int) -> dict[str, dict]:
    """compute_metrics per policy. `signals_total` counts signals once (not per policy)."""
    names: list[str] = []
    for t in trades:
        if t.policy not in names:
            names.append(t.policy)
    return {n: compute_metrics([t for t in trades if t.policy == n], signals_total) for n in names}


def compare_policies(trades: list[PaperTrade], order: Optional[list[str]] = None) -> list[dict]:
    """One row per exit policy: trades, wins, losses, win_rate, net_pnl, avg_pnl, profit_factor, max_drawdown,
    max_loss_pct (worst single-trade net loss / entry cost), stopped_out, held_count/held_wins/held_losses/held_net_pnl (trades held to settlement), avg_hold_s, avg_peak_gain_pct and the share of closed trades whose peak net gain reached +40/60/80/100%."""
    by = compute_by_policy(trades, 0)
    names = list(order or []) + [n for n in by if n not in (order or [])]
    for n in names:
        by.setdefault(n, compute_metrics([], 0))  # configured policies with no trades yet still get a row
    rows = []
    for n in names:
        m = by[n]
        closed = [t for t in trades if t.policy == n and t.status == "closed" and t.pnl is not None]
        peaks = [t.peak_gain_pct for t in closed if t.peak_gain_pct is not None]
        row = {
            "policy": n, "trades": m["executable_trades"], "wins": m["wins"], "losses": m["losses"], "win_rate": m["win_rate"],
            "net_pnl": m["net_pnl"], "avg_pnl": m["avg_pnl"], "avg_stake": m["avg_stake"], "return_on_stake": m["return_on_stake"], "profit_factor": m["profit_factor"],
            "max_drawdown": m["max_drawdown"], "avg_hold_s": m["avg_hold_s"],
            "max_loss_pct": m["max_loss_pct"], "stopped_out": m["stopped_out"],
            "held_count": m["held_count"], "held_wins": m["held_wins"], "held_losses": m["held_losses"], "held_net_pnl": m["held_net_pnl"],
            "avg_peak_gain_pct": (sum(peaks) / len(peaks)) if peaks else None,
        }
        for lv in PEAK_LEVELS:
            row[f"peak_ge_{int(lv * 100)}"] = (sum(1 for p in peaks if p >= lv - 1e-9) / len(peaks)) if peaks else None
        rows.append(row)
    return rows


def full_metrics(trades: list[PaperTrade], signals_total: int, primary: str, order: Optional[list[str]] = None) -> dict:
    """Primary-policy metrics in the classic shape + `by_policy` + `compare` rows. Signals are counted once."""
    out = compute_metrics(prim_trades(trades, primary), signals_total)
    out["primary_policy"] = primary
    out["by_policy"] = compute_by_policy(trades, signals_total)
    out["compare"] = compare_policies(trades, order)
    return out
