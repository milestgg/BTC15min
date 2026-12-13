"""Chronological replay of recorded raw events through the SAME engine tick logic (no network).

    python -m backend.paper_trading.replay --start 2026-12-12T00:00:00 --end 2026-12-12T06:00:00 \\
        [--data data/raw] [--set reversal.enabled.fvg=false ...] [--compare reversal.enabled.fvg=false ...]

Events are fed in timestamp order through `MarketDataHub.apply_raw_event` with a `SimClock`; between events the
clock advances in `engine_tick_ms` steps and `Engine.tick` runs, so nothing after the current simulated time is
ever visible (no look-ahead). Only recorded events are used - nothing is fabricated or interpolated.
Signals / paper trades are kept in memory (the live SQLite DB is never touched unless `--db` is given).
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import sys
from collections import Counter
from pathlib import Path
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Iterable, Iterator, Optional

import yaml

from backend.api.engine import Engine
from backend.core.clock import SimClock
from backend.core.config import Settings, _deep_merge, load_settings
from backend.core.logging_setup import setup_logging
from backend.core.models import PaperTrade, Signal, to_jsonable
from backend.ingestion.hub import MarketDataHub
from backend.paper_trading.metrics import compare_policies, full_metrics
from backend.storage.parquet_recorder import iter_raw_events
from backend.storage.sqlite_store import SqliteStore

log = logging.getLogger(__name__)

EventSource = Callable[[], Iterable[tuple[float, str, dict]]]
TAIL_S = 90.0  # keep ticking this long after the last event so open paper trades can settle / time out


@dataclass
class ReplayResult:
    label: str
    metrics: dict
    signals: list[Signal] = field(default_factory=list)
    trades: list[PaperTrade] = field(default_factory=list)
    events: int = 0
    ticks: int = 0
    priced_ticks: int = 0
    start: Optional[float] = None
    end: Optional[float] = None
    overrides: dict = field(default_factory=dict)
    diagnostics: dict = field(default_factory=dict)

    @property
    def policy_rows(self) -> list[dict]:
        return self.metrics.get("compare", [])


# --------------------------------------------------------------------------- helpers
def parse_ts(s: str) -> float:
    """ISO-8601 (naive = UTC) or epoch seconds -> epoch seconds."""
    try:
        return float(s)
    except ValueError:
        pass
    dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def parse_override(spec: str) -> dict:
    """'a.b.c=value[,x.y=z]' -> nested dict; values parsed as YAML scalars (false, 1.5, [1,2] ...)."""
    out: dict = {}
    for part in _split_pairs(spec):
        if "=" not in part:
            raise ValueError(f"override must look like key.path=value, got {part!r}")
        key, val = part.split("=", 1)
        node = out
        keys = [k for k in key.strip().split(".") if k]
        if not keys:
            raise ValueError(f"empty key in {part!r}")
        for k in keys[:-1]:
            node = node.setdefault(k, {})
        node[keys[-1]] = yaml.safe_load(val.strip())
    return out


def _split_pairs(spec: str) -> list[str]:
    """Split on commas that are not inside [] brackets."""
    parts, depth, cur = [], 0, ""
    for ch in spec:
        if ch in "[{":
            depth += 1
        elif ch in "]}":
            depth -= 1
        if ch == "," and depth == 0:
            parts.append(cur)
            cur = ""
        else:
            cur += ch
    if cur.strip():
        parts.append(cur)
    return parts



# --------------------------------------------------------------------------- diagnostics
GATE_KEYS = ["data", "reversal", "opportunity", "undervaluation", "net_upside", "spread", "risk_reward", "time",
             "price_range", "depth", "entry_timing", "active_signal", "cooldown", "other"]
_GATE_PATTERNS: list[tuple[str, str]] = [
    ("order flow against", "entry_timing"), ("contract falling", "entry_timing"), ("btc not confirming", "entry_timing"),
    ("reversal not confirmed", "entry_timing"), ("edge not robust", "entry_timing"), ("stop too close", "entry_timing"),
    ("data not ok", "data"), ("fair value unavailable", "data"), ("no executable ask", "data"),
    ("reversal score", "reversal"), ("opportunity score", "opportunity"),
    ("undervalued", "undervaluation"), ("overvalued", "undervaluation"),
    ("no btc target", "net_upside"), ("net upside", "net_upside"),
    ("spread", "spread"), ("risk/reward", "risk_reward"), ("time remaining", "time"),
    ("entry ask", "price_range"), ("ask depth", "depth"),
    ("signal already open", "active_signal"), ("cooldown", "cooldown"),
]
_NUM_RE = re.compile(r"[-+]?\d+(?:\.\d+)?")


def gate_key(msg: str) -> str:
    """Normalize a ContractEvaluation.failed_gates string to a gate key."""
    m = msg.lower()
    for needle, key in _GATE_PATTERNS:
        if needle in m:
            return key
    return "other"


def normalize_reason(r: str) -> str:
    return re.sub(r"\s+", " ", _NUM_RE.sub("#", r)).strip()


def _pct(vals: list[float], q: float) -> Optional[float]:
    if not vals:
        return None
    v = sorted(vals)
    return v[min(len(v) - 1, int(q * (len(v) - 1) + 0.5))]


class ReplayDiagnostics:
    """Incremental per-tick aggregation of the engine's TickCtx / ScanResult (read-only; no effect on behaviour)."""

    SIDES = ("UP", "DOWN")

    def __init__(self, min_entry: float, max_entry: float, start: Optional[float]) -> None:
        self.min_entry, self.max_entry, self.start = min_entry, max_entry, start
        self.events_by_kind: Counter = Counter()
        self.ticks = 0
        self.ticks_data_ok = 0
        self.fail_reasons: Counter = Counter()
        self.tickers: set[str] = set()
        self.strike_secs: set[int] = set()
        self.scan_ticks = 0  # data_ok ticks with a scan result (gates evaluated)
        self.all_pass_ticks = 0
        self.new_signal_ticks = 0
        self.rev = {d: [] for d in self.SIDES}
        self.opp = {d: [] for d in self.SIDES}
        self.ask_in_range = {d: 0 for d in self.SIDES}
        self.ask_seen = {d: 0 for d in self.SIDES}
        self.gate_fail = {d: Counter() for d in self.SIDES}
        self.sole_blocker = {d: Counter() for d in self.SIDES}
        self.only_blocker_any = Counter()  # either side blocked solely by gate X

    def on_event(self, kind: str) -> None:
        self.events_by_kind[kind] += 1

    def on_tick(self, t: float, ctx: Any) -> None:
        if self.start is not None and t < self.start:
            return  # warm-up ticks are not part of the measured window
        self.ticks += 1
        if ctx is None:
            return
        m = ctx.market
        if m is not None:
            self.tickers.add(m.ticker)
            if m.strike is not None:
                self.strike_secs.add(int(t))
        if ctx.data_ok:
            self.ticks_data_ok += 1
        else:
            for r in ctx.reasons or []:
                self.fail_reasons[normalize_reason(r)] += 1
        scan = ctx.scan
        if scan is None or not ctx.data_ok:
            return
        self.scan_ticks += 1
        if scan.new_signals:
            self.new_signal_ticks += 1
        any_pass = False
        for d in self.SIDES:
            ev = scan.evaluations.get(d)
            if ev is None:
                continue
            self.rev[d].append(ev.reversal_score)
            self.opp[d].append(ev.opportunity_score)
            ask = ev.quote.ask
            if ask is not None:
                self.ask_seen[d] += 1
                if self.min_entry <= ask <= self.max_entry:
                    self.ask_in_range[d] += 1
            keys = {gate_key(g) for g in ev.failed_gates}
            for k in keys:
                self.gate_fail[d][k] += 1
            if not keys:
                any_pass = True
            elif len(keys) == 1:
                self.sole_blocker[d][next(iter(keys))] += 1
        if any_pass:
            self.all_pass_ticks += 1

    def summary(self) -> dict:
        n_s = self.scan_ticks
        frac = lambda c: (c / n_s if n_s else None)  # noqa: E731
        sides: dict = {}
        for d in self.SIDES:
            sides[d] = {
                "reversal_score_max": max(self.rev[d]) if self.rev[d] else None,
                "reversal_score_p90": _pct(self.rev[d], 0.9),
                "opportunity_score_max": max(self.opp[d]) if self.opp[d] else None,
                "opportunity_score_p90": _pct(self.opp[d], 0.9),
                "ask_in_entry_range_frac": (self.ask_in_range[d] / n_s if n_s else None),
                "ask_available_frac": (self.ask_seen[d] / n_s if n_s else None),
                "gate_fail_frac": {k: frac(self.gate_fail[d][k]) for k in GATE_KEYS},
                "all_but_gate_passed_frac": {k: frac(self.sole_blocker[d][k]) for k in GATE_KEYS},
            }
        return {
            "events_by_kind": dict(self.events_by_kind),
            "events_total": sum(self.events_by_kind.values()),
            "ticks": self.ticks,
            "ticks_data_ok": self.ticks_data_ok,
            "data_ok_frac": (self.ticks_data_ok / self.ticks if self.ticks else None),
            "top_data_fail_reasons": [{"reason": r, "ticks": c} for r, c in self.fail_reasons.most_common(3)],
            "markets_seen": len(self.tickers),
            "seconds_with_strike_market": len(self.strike_secs),
            "scanned_ticks": n_s,
            "sides": sides,
            "ticks_all_gates_passed": self.all_pass_ticks,
            "ticks_with_new_signal": self.new_signal_ticks,
        }


def diagnostics_text(label: str, d: dict) -> str:
    f = lambda x, nd=1: "-" if x is None else f"{100 * x:.{nd}f}%"  # noqa: E731
    g = lambda x: "-" if x is None else f"{x:.1f}"  # noqa: E731
    out = [f"== diagnostics [{label}] =="]
    out.append("events: " + (", ".join(f"{k}={v}" for k, v in sorted(d["events_by_kind"].items())) or "none") + f"  (total {d['events_total']})")
    out.append(f"ticks: {d['ticks']}  data_ok: {d['ticks_data_ok']} ({f(d['data_ok_frac'])})  scanned (data_ok+market): {d['scanned_ticks']}")
    rs = d["top_data_fail_reasons"]
    out.append("top data_ok failures: " + ("; ".join(f"{x['reason']} [{x['ticks']}]" for x in rs) if rs else "none"))
    out.append(f"markets seen: {d['markets_seen']}  seconds with strike market: {d['seconds_with_strike_market']}")
    for side, s in d["sides"].items():
        out.append(f"{side}: reversal max {g(s['reversal_score_max'])} p90 {g(s['reversal_score_p90'])} | "
                   f"opportunity max {g(s['opportunity_score_max'])} p90 {g(s['opportunity_score_p90'])} | "
                   f"ask in entry range {f(s['ask_in_entry_range_frac'])}")
    rows = [["gate", "UP fail%", "DOWN fail%", "UP only-this-fails%", "DOWN only-this-fails%"]]
    for k in GATE_KEYS:
        u, dn = d["sides"]["UP"], d["sides"]["DOWN"]
        rows.append([k, f(u["gate_fail_frac"][k]), f(dn["gate_fail_frac"][k]),
                     f(u["all_but_gate_passed_frac"][k]), f(dn["all_but_gate_passed_frac"][k])])
    w = [max(len(r[i]) for r in rows) for i in range(5)]
    for i, r in enumerate(rows):
        out.append("  ".join(c.ljust(w[j]) if j == 0 else c.rjust(w[j]) for j, c in enumerate(r)))
        if i == 0:
            out.append("  ".join("-" * x for x in w))
    out.append(f"ticks with every gate passed (either side): {d['ticks_all_gates_passed']}  (ticks emitting a new signal: {d['ticks_with_new_signal']})")
    return "\n".join(out)


# --------------------------------------------------------------------------- core
def run_replay(
    settings: Settings,
    events: EventSource,
    start: Optional[float] = None,
    end: Optional[float] = None,
    warmup_s: float = 0.0,
    label: str = "baseline",
    store: Optional[SqliteStore] = None,
    overrides: Optional[dict] = None,
    on_tick: Optional[Callable[[float, Any, Engine], None]] = None,
) -> ReplayResult:
    """Replay `events()` (chronological (ts, kind, payload)) through a fresh engine; return signals/trades/metrics.
    `on_tick(t, ctx, engine)` (optional, read-only research hook, e.g. backend.research.entry_study) runs after every engine tick."""
    clock = SimClock(0.0)
    hub = MarketDataHub(settings, clock=clock)
    engine = Engine(settings, clock=clock, store=store, hub=hub, build_state=False, publish=False)
    if start is not None:
        engine.warmup_until = start  # signals stay disabled while the indicators warm up
    tick_s = settings.app.engine_tick_ms / 1000.0
    nxt: Optional[float] = None
    last_ts = 0.0
    n_events = n_ticks = n_priced = 0
    diag = ReplayDiagnostics(settings.scanner.min_entry_price, settings.scanner.max_entry_price, start)

    def do_tick(t: float) -> None:
        nonlocal n_ticks, n_priced
        clock.set(t)
        ctx = engine.tick(t)
        diag.on_tick(t, ctx)
        if on_tick is not None and ctx is not None:
            on_tick(t, ctx, engine)
        n_ticks += 1
        if ctx is not None and ctx.fv is not None:
            n_priced += 1

    for ts, kind, payload in events():
        if end is not None and ts > end:
            break
        if nxt is None:
            nxt = ts
        while nxt <= ts:
            do_tick(nxt)
            nxt += tick_s
        clock.set(ts)
        try:
            hub.apply_raw_event(kind, payload)
        except Exception:  # noqa: BLE001 - one malformed record must not abort the replay
            log.exception("could not apply recorded %s event", kind)
        n_events += 1
        diag.on_event(kind)
        last_ts = ts
    if nxt is not None:
        stop = last_ts + TAIL_S
        while nxt <= stop:
            do_tick(nxt)
            nxt += tick_s

    trades = engine.paper.all_trades()
    signals = sorted(engine.signals.values(), key=lambda s: s.ts)
    pp = settings.paper
    metrics = full_metrics(trades, engine.signals_total, pp.primary_policy, [d['name'] for d in pp.exit_policies])
    return ReplayResult(
        label=label, metrics=metrics, signals=signals, trades=trades, events=n_events, ticks=n_ticks,
        priced_ticks=n_priced, start=start, end=end, overrides=overrides or {}, diagnostics=diag.summary(),
    )


def replay_from_disk(
    settings: Settings,
    data_dir: str,
    start: Optional[float],
    end: Optional[float],
    warmup_s: float = 0.0,
    label: str = "baseline",
    store: Optional[SqliteStore] = None,
    overrides: Optional[dict] = None,
) -> ReplayResult:
    read_from = None if start is None else start - warmup_s
    return run_replay(
        settings, lambda: iter_raw_events(data_dir, read_from, end), start, end, warmup_s, label, store, overrides
    )


def run_comparison(
    base: Settings,
    variants: list[tuple[str, dict]],
    events: EventSource,
    start: Optional[float] = None,
    end: Optional[float] = None,
    warmup_s: float = 0.0,
    base_overrides: Optional[dict] = None,
) -> list[ReplayResult]:
    """Baseline followed by each override set, each replayed chronologically from scratch."""
    results = [run_replay(base, events, start, end, warmup_s, "baseline", overrides=base_overrides)]
    for label, ov in variants:
        results.append(run_replay(base.merged(ov), events, start, end, warmup_s, label, overrides=ov))
    return results


# --------------------------------------------------------------------------- output
def _fmt(x: Any, nd: int = 2, pct: bool = False) -> str:
    if x is None:
        return "-"
    if pct:
        return f"{100.0 * x:.1f}%"
    return f"{x:.{nd}f}"


def comparison_table(results: list[ReplayResult]) -> str:
    cols = ["variant", "signals", "trades", "not_filled", "win_rate", "net_pnl", "avg_pnl", "profit_factor", "max_dd", "avg_hold_s"]
    rows = [cols]
    for r in results:
        m = r.metrics
        rows.append([
            r.label, str(m["total_signals"]), str(m["executable_trades"]), str(m["not_filled"]),
            _fmt(m["win_rate"], pct=True), _fmt(m["net_pnl"]), _fmt(m["avg_pnl"], 3),
            _fmt(m["profit_factor"]), _fmt(m["max_drawdown"]), _fmt(m["avg_hold_s"], 0),
        ])
    widths = [max(len(row[i]) for row in rows) for i in range(len(cols))]
    lines = ["  ".join(c.ljust(widths[i]) if i == 0 else c.rjust(widths[i]) for i, c in enumerate(row)) for row in rows]
    lines.insert(1, "  ".join("-" * w for w in widths))
    return "\n".join(lines)


def _render(rows: list[list[str]]) -> str:
    widths = [max(len(row[i]) for row in rows) for i in range(len(rows[0]))]
    lines = ["  ".join(c.ljust(widths[i]) if i < 2 else c.rjust(widths[i]) for i, c in enumerate(row)) for row in rows]
    lines.insert(1, "  ".join("-" * w for w in widths))
    return "\n".join(lines)


POLICY_COLS = ["run", "policy", "signals", "trades", "wins", "losses", "win_rate", "net_pnl", "avg_pnl", "profit_factor",
               "max_dd", "stopped", "held", "held_W/L", "held_net", "max_loss%", "avg_hold_s", "avg_peak%", "pk>=40%", "pk>=60%", "pk>=80%", "pk>=100%"]


def policy_table_rows(results: list[ReplayResult]) -> list[dict]:
    """Rows = run (profile / variant) x exit policy."""
    out = []
    for r in results:
        for row in r.policy_rows:
            out.append({"run": r.label, "signals": r.metrics["total_signals"], **row})
    return out


def policy_table(results: list[ReplayResult]) -> str:
    rows = [POLICY_COLS]
    for d in policy_table_rows(results):
        rows.append([
            d["run"], d["policy"], str(d["signals"]), str(d["trades"]), str(d["wins"]), str(d["losses"]),
            _fmt(d["win_rate"], pct=True), _fmt(d["net_pnl"]), _fmt(d["avg_pnl"], 3), _fmt(d["profit_factor"]),
            _fmt(d["max_drawdown"]), str(d["stopped_out"]),
            str(d.get("held_count", 0)), f'{d.get("held_wins", 0)}/{d.get("held_losses", 0)}', _fmt(d.get("held_net_pnl", 0.0)),
            _fmt(d["max_loss_pct"], pct=True), _fmt(d["avg_hold_s"], 0),
            _fmt(d["avg_peak_gain_pct"], pct=True),
            _fmt(d["peak_ge_40"], pct=True), _fmt(d["peak_ge_60"], pct=True), _fmt(d["peak_ge_80"], pct=True),
            _fmt(d["peak_ge_100"], pct=True),
        ])
    return _render(rows)


def load_profile(path: str) -> tuple[str, dict]:
    """(label, partial settings dict) from a profile YAML. Label = top-level `label:` key or the file name stem."""
    p = Path(path)
    raw = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    if not isinstance(raw, dict):
        raise ValueError(f"profile {path} must be a YAML mapping")
    label = str(raw.pop("label", None) or p.stem)
    return label, raw


# --------------------------------------------------------------------------- CLI
def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Replay recorded raw events through the engine (paper trading only)")
    ap.add_argument("--start", required=True, help="ISO-8601 (UTC if naive) or epoch seconds")
    ap.add_argument("--end", required=True)
    ap.add_argument("--data", default="data/raw", help="raw-event directory (live: data/raw, mock: data/raw_mock)")
    ap.add_argument("--set", dest="sets", action="append", default=[], metavar="K.PATH=V",
                    help="override a setting for all runs; values are YAML/JSON (lists/dicts ok, e.g. paper.exit_policies=[{name: a, tp_pct: 0.4}])")
    ap.add_argument("--profile", action="append", default=[], metavar="PATH.yaml",
                    help="config profile (partial nested settings merged over the live settings; label = `label:` key or filename); repeatable")
    ap.add_argument("--json-out", metavar="PATH", help="also write the profile x exit-policy comparison table as JSON")
    ap.add_argument("--compare", action="append", default=[], metavar="K.PATH=V", help="extra variant vs baseline (repeatable)")
    ap.add_argument("--warmup", type=float, default=300.0, help="seconds of events before --start used only to warm up indicators (default 300)")
    ap.add_argument("--db", help="also persist the (baseline) run's signals/trades to this SQLite file")
    ap.add_argument("--config", help="settings YAML (default config/settings.yaml)")
    ap.add_argument("--json", action="store_true", help="print JSON only")
    ap.add_argument("--list-trades", action="store_true", help="include individual trades in the JSON output")
    ap.add_argument("--log-level", default="WARNING")
    args = ap.parse_args(argv)

    setup_logging(args.log_level, False)
    start, end = parse_ts(args.start), parse_ts(args.end)
    if end <= start:
        ap.error("--end must be after --start")
    settings = load_settings(args.config)
    base_over: dict = {}
    for s in args.sets:
        base_over = _deep_merge(base_over, parse_override(s))
    if base_over:
        settings = settings.merged(base_over)

    def events() -> Iterator[tuple[float, str, dict]]:
        return iter_raw_events(args.data, start - args.warmup, end)

    if args.db:
        live = Path(settings.app.sqlite_path).resolve()
        if Path(args.db).resolve() == live:
            ap.error(f"--db must not be the live database ({live}); use a temp path")
    store = SqliteStore(args.db) if args.db else None
    try:
        if args.profile:
            results = []
            for pth in args.profile:
                label, prof = load_profile(pth)
                ps = settings.merged(prof)
                for w in ps.config_warnings():
                    print(f"warning [{label}]: {w}", file=sys.stderr)
                results.append(run_replay(ps, events, start, end, args.warmup, label, store if not results else None, _deep_merge(base_over, prof)))
        elif args.compare:
            variants = [(c, parse_override(c)) for c in args.compare]
            results = run_comparison(settings, variants, events, start, end, args.warmup, base_over)
        else:
            results = [run_replay(settings, events, start, end, args.warmup, "baseline", store, base_over)]
    finally:
        if store is not None:
            store.close()

    n_ev = results[0].events
    if n_ev == 0:
        print(f"No recorded events found in {args.data!r} between the given times.", file=sys.stderr)
        return 2
    run_info = {"start": args.start, "end": args.end, "data": args.data, "events": n_ev,
                "ticks": results[0].ticks, "priced_ticks": results[0].priced_ticks}
    runs = []
    for r in results:
        d: dict = {"label": r.label, "overrides": r.overrides, "metrics": r.metrics}
        if args.list_trades:
            d["trades"] = to_jsonable(r.trades)
        runs.append(d)
    table_rows = policy_table_rows(results)
    diag_by_label = {r.label: r.diagnostics for r in results}
    if args.json_out:
        Path(args.json_out).write_text(json.dumps({**run_info, "rows": table_rows, "diagnostics": diag_by_label}, indent=2, default=str), encoding="utf-8")
    if args.compare or args.profile:
        if args.json:
            print(json.dumps({**run_info, "runs": runs, "rows": table_rows, "diagnostics": diag_by_label}, indent=2, default=str))
        else:
            print(comparison_table(results))
            print()
            print(policy_table(results))
            for r in results:
                print()
                print(diagnostics_text(r.label, r.diagnostics))
    else:
        out = {**runs[0]["metrics"], "_run": run_info, "diagnostics": results[0].diagnostics}
        if args.list_trades:
            out["trades"] = runs[0]["trades"]
        print(json.dumps(out, indent=2, default=str))
        if not args.json:
            print()
            print(policy_table(results))
            print()
            print(diagnostics_text(results[0].label, results[0].diagnostics))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
