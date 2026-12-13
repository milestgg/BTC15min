"""Entry study: what would have happened if we had entered EVERY plausible candidate, and which simple rules separate the
winners from the losers?

    python -m backend.research.entry_study --data data/raw --start 2026-12-12T16:20:00 --end 2026-12-12T19:16:00 \\
        --out data/research/entry_study [--sample-s 5] [--split 2026-12-12T18:00:00] [--reuse]

Method (see docs/ENTRY_STUDY.md):
1. Replay the recorded events through the SAME engine tick logic used live / by `backend.paper_trading.replay`
   (official-BRTI analysis, no look-ahead).
2. Every `sample_s` seconds, for each side (UP / DOWN) with a valid quote and fair value, a CANDIDATE entry is created. NO entry
   gate is applied except basic sanity (ask in [0.03, 0.90], spread <= scanner.max_spread, time remaining >= scanner.min_time_remaining_s).
3. Each candidate records its features at entry (reversal / opportunity score and every component, valuation, quote, order
   flow, contract and BTC momentum, structure, sweep, distance to invalidation ...) and is then traded to its end by a private
   `PaperTrader` using the CURRENT exit rules exactly as live ($ sizing, execution delay, fees, book walking, trailing TP, stops,
   invalidation, soft exits, hold-to-settle). Candidates never influence each other (each is simulated independently).
4. Output: candidates.parquet (+ candidates.csv), summary.md / summary.json with the filter study (backend.research.entry_analysis).

Statistics are used only OFFLINE to choose thresholds. The engine itself stays transparent rules/thresholds (no ML).
"""

from __future__ import annotations

import argparse
import csv
import json
import logging
import math
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

from backend.api.engine import Engine
from backend.core.config import Settings, _deep_merge, load_settings
from backend.core.logging_setup import setup_logging
from backend.core.models import KalshiMarket, Signal
from backend.opportunity_scanner.entry_features import EntryHistory, compute_entry_features
from backend.opportunity_scanner.exits import check_exits
from backend.opportunity_scanner.scanner import DIRECTIONS, OpportunityScanner
from backend.opportunity_scanner.targets import atr_for
from backend.paper_trading.metrics import stake_of
from backend.paper_trading.replay import gate_key, parse_override, parse_ts, run_replay
from backend.paper_trading.simulator import PaperTrader
from backend.pricing.execution import contract_quote
from backend.pricing.fees import make_fee_fn
from backend.storage.parquet_recorder import iter_raw_events

log = logging.getLogger(__name__)

LABEL_UP, LABEL_DOWN, LABEL_WINDOW_S = 0.25, -0.25, 180.0
BASE_MIN_ASK, BASE_MAX_ASK = 0.03, 0.90
NAN = float("nan")
FACTORS = ("sweep", "sr", "structure", "orderflow", "volume_absorption", "fvg", "momentum")
# Gates that depend on the engine's own signal bookkeeping (not on the candidate) are ignored for `pass_live_gates`.
BOOKKEEPING_GATES = {"cooldown", "active_signal"}


def _f(x: Any) -> float:
    return NAN if x is None else float(x)


@dataclass
class _Label:
    """'+25% net before -25% net within 180 s' tracker, from the executable best bid net of the exit fee."""

    start: float
    deadline: float
    qty: float
    stake: float
    outcome: Optional[float] = None  # 1 = +25% first, 0 = -25% first, -1 = neither within the window
    t_hit: Optional[float] = None


class CandidateCollector:
    """Creates candidates on a fixed time grid and trades each with a private PaperTrader. Hook: `on_tick(t, ctx, engine)`."""

    def __init__(self, settings: Settings, sample_s: float = 5.0) -> None:
        self.settings = settings
        self.sample_s = float(sample_s)
        pp = settings.paper
        prim = next((d for d in pp.exit_policies if d.get("name") == pp.primary_policy), (pp.exit_policies[0] if pp.exit_policies else None))
        self.policy_name = prim["name"] if prim else "default"
        self.pst = settings.merged({"paper": {"exit_policies": [prim]}}) if prim else settings
        self.pt = PaperTrader(self.pst)
        self.scanner = OpportunityScanner(settings)  # only used for _make_signal (identical Signal construction)
        self.hist = EntryHistory()
        self.active: dict[str, Signal] = {}
        self.rows: dict[str, dict] = {}
        self.labels: dict[str, _Label] = {}
        self.done: list[dict] = []
        self._bucket: Optional[int] = None
        self._ticker: Optional[str] = None
        self._reconciled: set[str] = set()
        self._close_ts: dict[str, float] = {}
        self._last_harvest = 0.0
        self.config_hash = settings.config_hash()
        self.n_ticks = 0

    # ------------------------------------------------------------------ hook
    def on_tick(self, t: float, ctx: Any, engine: Engine) -> None:
        hub, st = engine.hub, self.pst
        market, analysis, scan = ctx.market, ctx.analysis, ctx.scan
        self.n_ticks += 1
        if market is not None:
            self._close_ts[market.ticker] = market.close_ts
        if market is not None and analysis is not None and scan is not None:
            quotes = {d: scan.evaluations[d].quote for d in DIRECTIONS}
            self.hist.update(t, analysis.price, quotes)
            if self._ticker != market.ticker:  # same as scanner.on_market_change: signals of other markets expire (no exit alert)
                for sid in [k for k, s in self.active.items() if s.ticker != market.ticker]:
                    del self.active[sid]
                self._ticker = market.ticker
            # 1. exits of tracked candidates (scanner semantics), then the defensive checks of shadowed ones (engine semantics)
            for sid, sig in list(self.active.items()):
                a = check_exits(sig, t, analysis, ctx.fv, quotes[sig.direction], market, st, ctx.data_ok)
                if a is not None:
                    sig.status, sig.exit_reason, sig.exit_ts = "exited", a.reason, t
                    del self.active[sid]
                    self.pt.on_exit_alert(a, t)
            for sig in self.pt.shadow_signals():
                q = contract_quote(hub.kalshi_book, sig.direction, st.scanner.depth_ticks, t, market.price_ranges)
                a = check_exits(sig, t, analysis, ctx.fv, q, market, st, ctx.data_ok, defensive_only=True, hold_events=[])
                if a is not None:
                    self.pt.on_exit_alert(a, t)
            # 2. new candidates on the sampling grid
            if ctx.data_ok and ctx.fv is not None:
                bucket = int(t // self.sample_s)
                if bucket != self._bucket:
                    self._bucket = bucket
                    for d in DIRECTIONS:
                        self._maybe_candidate(d, t, ctx, scan.evaluations[d], market)
            self._update_labels(t, quotes, market)
        self.pt.on_tick(t, hub.kalshi_book, market, engine._latest_settle, engine._latest_settle_src, ctx.fv)
        for tk, res in list(hub.settlements.items()):  # official result arrived: same reconciliation as the engine
            if tk not in self._reconciled:
                self._reconciled.add(tk)
                self.pt.reconcile(tk, str(res.get("result") or "").lower(), res.get("expiration_value"))
        if t - self._last_harvest >= 20.0:
            self._last_harvest = t
            self._harvest(t)

    # ------------------------------------------------------------------ candidates
    def _maybe_candidate(self, d: str, t: float, ctx: Any, ev: Any, market: KalshiMarket) -> None:
        sc = self.settings.scanner
        q = ev.quote
        tau = market.tau(t)
        if q.ask is None or not (BASE_MIN_ASK <= q.ask <= BASE_MAX_ASK):
            return
        if q.spread is None or q.spread > sc.max_spread + 1e-9 or tau < sc.min_time_remaining_s:
            return
        if ev.fair_value is None or ev.quantity <= 0 or ev.stake is None:
            return
        analysis, fv = ctx.analysis, ctx.fv
        sig = self.scanner._make_signal(d, ev, analysis, fv, market, t, self.config_hash)  # type: ignore[arg-type]
        sig.basis, sig.btc_price_brti, sig.btc_target_brti, sig.btc_invalidation_brti = 0.0, sig.btc_price, sig.btc_target, sig.btc_invalidation
        atr = atr_for(analysis, self.settings)
        feats = compute_entry_features(d, analysis, self.hist, t, atr, self.settings, ev.btc_invalidation, ev.btc_target)
        row = self._row(sig, d, t, ctx, ev, market, tau, atr, feats)
        self.rows[sig.id] = row
        self.active[sig.id] = sig
        self.pt.on_signal(sig, t)
        fee_fn = make_fee_fn(self.settings.kalshi, market.fee_multiplier)
        start = t + self.settings.paper.execution_delay_ms / 1000.0
        self.labels[sig.id] = _Label(start=start, deadline=start + LABEL_WINDOW_S, qty=ev.quantity, stake=ev.stake)

    def _row(self, sig: Signal, d: str, t: float, ctx: Any, ev: Any, market: KalshiMarket, tau: float, atr: float, f: Any) -> dict:
        analysis, fv = ctx.analysis, ctx.fv
        sgn = f.sgn
        rs = analysis.bullish if d == "UP" else analysis.bearish
        q = ev.quote
        ind60 = analysis.indicators.get(60)
        fail_keys = {gate_key(g) for g in ev.failed_gates}
        r: dict[str, Any] = {
            "sid": sig.id, "ts": t, "ticker": market.ticker, "close_ts": market.close_ts, "side": d,
            "tau_s": tau, "elapsed_s": 900.0 - tau,
            "setup_type": ev.setup_type, "regime": analysis.regime,
            "price": analysis.price, "strike": market.strike, "atr": atr, "atr_bps": atr / analysis.price * 1e4,
            "realized_vol": _f(ind60.realized_vol_annual if ind60 else None), "sigma_per_s": fv.sigma_per_sec,
            "dist_strike_atr": sgn * (analysis.price - (market.strike or analysis.price)) / atr,
            "rev_score": ev.reversal_score, "rev_raw": _f(rs.raw_score if rs else None),
            "rev_penalty": sum(p.points for p in rs.penalties) if rs else NAN,
            "opp_score": ev.opportunity_score,
            "ask": q.ask, "bid": _f(q.bid), "spread": _f(q.spread), "ask_depth": q.ask_depth, "bid_depth": q.bid_depth,
            "fv": ev.fair_value, "fv_low": _f(ev.fair_value_low), "fv_high": _f(ev.fair_value_high),
            "underv_c": _f(None if ev.undervaluation is None else ev.undervaluation * 100.0), "underv_pct": _f(ev.undervaluation_pct),
            "fv_low_gap_c": _f(None if ev.fair_value_low is None else (ev.fair_value_low - q.ask) * 100.0),
            "net_upside_c": _f(None if ev.net_upside is None else ev.net_upside * 100.0), "net_upside_pct": _f(ev.net_upside_pct),
            "downside_c": _f(None if ev.downside is None else ev.downside * 100.0), "rr": _f(ev.risk_reward),
            "qty": ev.quantity, "stake_est": _f(ev.stake),
            "cvd_signed": f.cvd_signed, "obi_signed": _f(f.obi_signed), "aggr_signed": f.aggr_signed,
            "struct_event": f.struct_event, "struct_age_s": _f(f.struct_age_s),
            "sweep_status": f.sweep_status, "sweep_age_s": _f(f.sweep_age_s), "sweep_quality": _f(f.sweep_quality),
            "off_extreme_atr": _f(f.off_extreme_atr), "inv_dist_atr": _f(f.inv_dist_atr), "target_dist_atr": _f(f.target_dist_atr),
            "pass_live_gates": not (fail_keys - BOOKKEEPING_GATES), "fail_gates": " | ".join(ev.failed_gates),
        }
        for fc in rs.factors if rs else []:
            r[f"rev_{fc.factor}"] = fc.points
        for fac in FACTORS:
            r.setdefault(f"rev_{fac}", NAN)
        for k, v in ev.components.items():
            r[f"comp_{k}"] = v
        for k in (5, 15, 30):
            r[f"bid_chg_{k}_c"] = _f(None if f.bid_chg.get(k) is None else f.bid_chg[k] * 100.0)
            r[f"mid_chg_{k}_c"] = _f(None if f.mid_chg.get(k) is None else f.mid_chg[k] * 100.0)
        for k in (5, 15, 30, 60):
            r[f"btc_mom_{k}_atr"] = _f(f.btc_mom_atr.get(k))
            r[f"btc_mom_{k}_usd"] = _f(f.btc_mom_usd.get(k))
        return r

    # ------------------------------------------------------------------ label (+25% before -25% within 180 s)
    def _update_labels(self, t: float, quotes: dict, market: KalshiMarket) -> None:
        fee_fn = make_fee_fn(self.settings.kalshi, market.fee_multiplier)
        for sid, lb in list(self.labels.items()):
            if lb.outcome is not None:
                continue
            row = self.rows[sid]
            if t >= lb.start and row["ticker"] == market.ticker:
                bid = quotes[row["side"]].bid
                if bid is not None and lb.stake > 0:
                    net = (bid * lb.qty - fee_fn(bid, lb.qty) - lb.stake) / lb.stake
                    if net >= LABEL_UP:
                        lb.outcome, lb.t_hit = 1.0, t - lb.start
                    elif net <= LABEL_DOWN:
                        lb.outcome, lb.t_hit = 0.0, t - lb.start
            if lb.outcome is None and (t >= lb.deadline or t >= row["close_ts"]):
                lb.outcome = -1.0

    # ------------------------------------------------------------------ outcomes
    def _harvest(self, now: float, force: bool = False) -> None:
        for sid in list(self.rows):
            tids = self.pt._by_signal.get(sid)
            if not tids:
                continue
            tr = self.pt.trades[tids[0]]
            if tr.status in ("pending", "open"):
                continue
            lb = self.labels.get(sid)
            row = self.rows[sid]
            if not force and (now < row["close_ts"] + 90.0 or (lb is not None and lb.outcome is None)):
                continue  # keep until the official settlement reconciliation had a chance to run
            self._finish(sid, tr, lb, resolved=True)

    def _finish(self, sid: str, tr: Any, lb: Optional[_Label], resolved: bool) -> None:
        row = self.rows.pop(sid)
        filled = tr.status == "closed" and tr.pnl is not None
        stake = stake_of(tr) if filled else NAN
        row.update({
            "filled": bool(filled), "resolved": bool(resolved and tr.status in ("closed", "not_filled")),
            "pnl": float(tr.pnl) if filled else NAN, "stake": stake,
            "ret": (float(tr.pnl) / stake) if (filled and stake > 0) else NAN,
            "exit_reason": tr.exit_reason or tr.status, "hold_s": _f(tr.hold_s), "peak_gain_pct": _f(tr.peak_gain_pct),
            "entry_price": _f(tr.entry_price), "exit_ts": _f(tr.exit_ts), "entry_note": tr.note or "",
            "label": (NAN if lb is None or lb.outcome is None else lb.outcome), "label_t_s": _f(lb.t_hit if lb else None),
        })
        self.done.append(row)
        self.labels.pop(sid, None)
        self.active.pop(sid, None)
        self.pt.forget_signal(sid)

    def finish(self) -> list[dict]:
        """Harvest what is left. Candidates whose trade never finished (data ended) are kept with resolved=False."""
        self._harvest(1e18, force=True)
        for sid in list(self.rows):
            tids = self.pt._by_signal.get(sid)
            tr = self.pt.trades[tids[0]] if tids else None
            if tr is None:
                self.rows.pop(sid)
                continue
            self._finish(sid, tr, self.labels.get(sid), resolved=False)
        self.done.sort(key=lambda r: (r["ts"], r["side"]))
        return self.done


# --------------------------------------------------------------------------- run / io
def neutral_entry_gates(settings: Settings) -> Settings:
    """Settings with every optional entry-timing gate switched off (the study evaluates raw candidates; the report applies the
    filters offline). Imported lazily so the study also works on older settings without these keys."""
    try:
        from backend.opportunity_scanner.entry_gates import NEUTRAL_OVERRIDES

        return settings.merged({"scanner": dict(NEUTRAL_OVERRIDES)})
    except ImportError:  # pragma: no cover
        return settings


def collect_from_events(settings: Settings, events: Callable[[], Iterable[tuple[float, str, dict]]], start: float, end: float,
                        sample_s: float = 5.0, warmup_s: float = 300.0) -> tuple[list[dict], dict]:
    """Replay `events()` (chronological (ts, kind, payload)) and return (candidate rows, run info)."""
    s = neutral_entry_gates(settings)
    col = CandidateCollector(s, sample_s)
    res = run_replay(s, events, start, end, warmup_s, "entry_study", on_tick=col.on_tick)
    rows = col.finish()
    info = {
        "events": res.events, "ticks": res.ticks, "priced_ticks": res.priced_ticks, "candidates": len(rows),
        "engine_signals": len(res.signals), "engine_trades_primary": res.metrics.get("executable_trades"),
        "engine_net_pnl": res.metrics.get("net_pnl"), "engine_return_on_stake": res.metrics.get("return_on_stake"),
        "engine_win_rate": res.metrics.get("win_rate"), "primary_policy": col.policy_name,
    }
    return rows, info


def collect_candidates(settings: Settings, data_dir: str, start: float, end: float, sample_s: float = 5.0, warmup_s: float = 300.0) -> tuple[list[dict], dict]:
    return collect_from_events(settings, lambda: iter_raw_events(data_dir, start - warmup_s, end), start, end, sample_s, warmup_s)


def write_candidates(rows: list[dict], out: Path) -> list[Path]:
    out.mkdir(parents=True, exist_ok=True)
    cols: list[str] = []
    for r in rows:
        for k in r:
            if k not in cols:
                cols.append(k)
    paths = []
    try:
        import pyarrow as pa
        import pyarrow.parquet as pq

        tbl = pa.table({c: [r.get(c) for r in rows] for c in cols})
        pq.write_table(tbl, out / "candidates.parquet")
        paths.append(out / "candidates.parquet")
    except Exception:  # noqa: BLE001
        log.exception("could not write parquet; CSV only")
    with open(out / "candidates.csv", "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=cols)
        w.writeheader()
        for r in rows:
            w.writerow({c: ("" if (isinstance(r.get(c), float) and math.isnan(r[c])) else r.get(c)) for c in cols})
    paths.append(out / "candidates.csv")
    return paths


def read_candidates(path: Path) -> list[dict]:
    import pyarrow.parquet as pq

    return pq.read_table(path).to_pylist()


# --------------------------------------------------------------------------- CLI
def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Entry study: simulate every candidate entry with the current exit rules, then test simple entry filters")
    ap.add_argument("--data", default="data/raw")
    ap.add_argument("--start", required=True, help="ISO-8601 (UTC if naive) or epoch seconds")
    ap.add_argument("--end", required=True)
    ap.add_argument("--out", required=True, help="output directory (candidates.parquet, summary.md, summary.json)")
    ap.add_argument("--sample-s", type=float, default=5.0, help="seconds between candidate samples (default 5)")
    ap.add_argument("--split", help="ISO time: candidates before it choose the rules (in-sample), after it are held out. Default: 60%% point of the data")
    ap.add_argument("--warmup", type=float, default=300.0)
    ap.add_argument("--config", help="settings YAML (default config/settings.yaml)")
    ap.add_argument("--set", dest="sets", action="append", default=[], metavar="K.PATH=V")
    ap.add_argument("--reuse", action="store_true", help="skip the replay if OUT/candidates.parquet exists; only redo the analysis")
    ap.add_argument("--log-level", default="WARNING")
    args = ap.parse_args(argv)

    setup_logging(args.log_level, False)
    start, end = parse_ts(args.start), parse_ts(args.end)
    if end <= start:
        ap.error("--end must be after --start")
    settings = load_settings(args.config)
    over: dict = {}
    for s in args.sets:
        over = _deep_merge(over, parse_override(s))
    if over:
        settings = settings.merged(over)
    out = Path(args.out)
    pq_path = out / "candidates.parquet"
    info: dict = {}
    if args.reuse and pq_path.exists():
        rows = read_candidates(pq_path)
        meta = out / "run_info.json"
        info = json.loads(meta.read_text(encoding="utf-8")) if meta.exists() else {}
    else:
        rows, info = collect_candidates(settings, args.data, start, end, args.sample_s, args.warmup)
        if not rows:
            print(f"No candidates found in {args.data!r} between the given times.", file=sys.stderr)
            return 2
        write_candidates(rows, out)
    info.update({"start": start, "end": end, "sample_s": args.sample_s, "data": args.data})
    (out / "run_info.json").parent.mkdir(parents=True, exist_ok=True)
    (out / "run_info.json").write_text(json.dumps(info, indent=2, default=str), encoding="utf-8")

    from backend.research.entry_analysis import build_report

    split = parse_ts(args.split) if args.split else None
    md, js = build_report(rows, info, settings, split)
    (out / "summary.md").write_text(md, encoding="utf-8")
    (out / "summary.json").write_text(json.dumps(js, indent=2, default=str), encoding="utf-8")
    print(md)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
