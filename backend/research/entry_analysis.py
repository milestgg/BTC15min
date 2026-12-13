"""Offline analysis of entry_study candidates: simple entry filters, in-sample vs held-out, window-clustered confidence.

Everything here is descriptive statistics on recorded data. The engine never imports this module; the chosen thresholds are
copied by hand into config/settings.yaml as plain scanner gates.

Honest-statistics rules used throughout:
* Candidates inside one 15-minute market window are strongly correlated (same BTC path, same book), so the EFFECTIVE sample size is
  the number of market windows. Confidence intervals come from a cluster bootstrap that resamples WINDOWS, not trades.
* The data is split by TIME at a window boundary (default first ~60% of windows = in-sample "IS"; the rest = out-of-sample "OOS").
  Rules are searched on IS only; OOS is only looked at to confirm.
* "Trades" are the candidates a filter would actually have turned into signals once the scanner's own de-duplication is applied
  (one open signal per market+side, 90 s cooldown, one side per tick) - this is what gives trades/hour.
"""

from __future__ import annotations

import itertools
import math
from dataclasses import dataclass
from typing import Any, Callable, Optional, Sequence

import numpy as np

from backend.core.config import Settings

Row = dict
Pred = Callable[[Row], bool]
WINDOW_S = 900.0
MIN_CAND_FOR_SEARCH = 40  # in-sample candidates a rule needs before it may enter the combination search
MIN_WINDOWS_FOR_SEARCH = 4  # ... spread over at least this many market windows
BOOT_N = 2000


def _ok(x: Any) -> bool:
    return x is not None and not (isinstance(x, float) and math.isnan(x))


def _ge(k: str, v: float) -> Pred:
    return lambda r: _ok(r.get(k)) and r[k] >= v


def _le(k: str, v: float) -> Pred:
    return lambda r: _ok(r.get(k)) and r[k] <= v


def _gt(k: str, v: float) -> Pred:
    return lambda r: _ok(r.get(k)) and r[k] > v


# --------------------------------------------------------------------------- de-duplication like the scanner
def dedupe(rows: Sequence[Row], cooldown_s: float = 90.0) -> list[Row]:
    """The candidates a scanner would really have signalled: one open signal per (market, side), `cooldown_s` between signals of
    a side, and only the higher-opportunity side when both qualify in the same step."""
    out: list[Row] = []
    last: dict[tuple[str, str], tuple[float, float]] = {}  # (ticker, side) -> (signal ts, trade end ts)
    by_ts: dict[float, list[Row]] = {}
    for r in rows:
        by_ts.setdefault(r["ts"], []).append(r)
    for ts in sorted(by_ts):
        cands = sorted(by_ts[ts], key=lambda r: -(r.get("opp_score") or 0.0))
        for r in cands:
            key = (r["ticker"], r["side"])
            prev = last.get(key)
            end = r["exit_ts"] if _ok(r.get("exit_ts")) else r["ts"] + 120.0
            if prev is not None and (ts < prev[1] or ts - prev[0] < cooldown_s):
                continue
            last[key] = (ts, end)
            out.append(r)
            break  # never both sides in one step
    return out


# --------------------------------------------------------------------------- statistics
@dataclass
class Stat:
    n_cand: int = 0
    cand_ret: Optional[float] = None  # mean pnl/stake over ALL candidates passing the filter (largest sample)
    cand_lo: Optional[float] = None  # 90% cluster-bootstrap (over market windows) interval of cand_ret
    cand_hi: Optional[float] = None
    cand_windows: int = 0
    n: int = 0  # de-duplicated trades (what the scanner would really have taken)
    n_windows: int = 0
    per_hour: Optional[float] = None
    win: Optional[float] = None
    ret: Optional[float] = None  # mean pnl/stake of the de-duplicated trades
    pnl: float = 0.0
    pf: Optional[float] = None
    pos_windows: int = 0
    label_rate: Optional[float] = None  # share of decided candidates that hit +25% before -25% (<= 180 s)

    def row(self) -> list[str]:
        f = lambda x, p=1: "-" if x is None else f"{x:.{p}f}"  # noqa: E731
        pc = lambda x: "-" if x is None else f"{100 * x:.1f}%"  # noqa: E731
        sp = lambda x: "-" if x is None else f"{100 * x:+.1f}%"  # noqa: E731
        ci = "-" if self.cand_lo is None else f"[{100 * self.cand_lo:+.0f}, {100 * self.cand_hi:+.0f}]"
        return [str(self.n_cand), sp(self.cand_ret), ci, str(self.n), f(self.per_hour), pc(self.win), sp(self.ret), f(self.pnl, 2),
                f(self.pf, 2), pc(self.label_rate), f"{self.pos_windows}/{self.n_windows}"]


STAT_COLS = ["cand", "cand ret", "90% CI", "trades", "/h", "win%", "trade ret", "P&L $", "PF", "+25%b4-25%", "win+/win"]


def window_of(r: Row) -> str:
    return r["ticker"]


def _boot_ci(per_window: dict[str, tuple[float, int]], seed: int = 7) -> tuple[Optional[float], Optional[float]]:
    """90% interval of sum(ret)/sum(count) resampling whole market windows (the effective independent units)."""
    if len(per_window) < 3:
        return None, None
    s = np.array([v[0] for v in per_window.values()], dtype=float)
    c = np.array([v[1] for v in per_window.values()], dtype=float)
    rng = np.random.default_rng(seed)
    idx = rng.integers(0, len(s), size=(BOOT_N, len(s)))
    num, den = s[idx].sum(1), c[idx].sum(1)
    ok = den > 0
    if ok.sum() < 50:
        return None, None
    m = num[ok] / den[ok]
    return float(np.percentile(m, 5)), float(np.percentile(m, 95))


def compute_stat(cands: Sequence[Row], hours: float, ci: bool = True) -> Stat:
    st = Stat(n_cand=len(cands))
    if cands:
        st.cand_ret = float(np.mean([r["ret"] for r in cands]))
        dec = [r["label"] for r in cands if _ok(r.get("label")) and r["label"] >= 0]
        st.label_rate = (sum(1 for x in dec if x == 1.0) / len(dec)) if dec else None
        cw: dict[str, tuple[float, int]] = {}
        for r in cands:
            a = cw.get(r["ticker"], (0.0, 0))
            cw[r["ticker"]] = (a[0] + r["ret"], a[1] + 1)
        st.cand_windows = len(cw)
        if ci:
            st.cand_lo, st.cand_hi = _boot_ci(cw)
    tr = dedupe(cands)
    st.n = len(tr)
    if not tr:
        return st
    pnls = np.array([r["pnl"] for r in tr], dtype=float)
    rets = np.array([r["ret"] for r in tr], dtype=float)
    st.win = float((pnls > 0).mean())
    st.ret = float(rets.mean())
    st.pnl = float(pnls.sum())
    gw, gl = float(pnls[pnls > 0].sum()), float(-pnls[pnls < 0].sum())
    st.pf = (gw / gl) if gl > 0 else None
    st.per_hour = st.n / hours if hours > 0 else None
    pnl_w: dict[str, float] = {}
    for r in tr:
        pnl_w[window_of(r)] = pnl_w.get(window_of(r), 0.0) + r["pnl"]
    st.n_windows = len(pnl_w)
    st.pos_windows = sum(1 for v in pnl_w.values() if v > 0)
    return st


def md_table(header: Sequence[str], rows: Sequence[Sequence[str]]) -> str:
    out = ["| " + " | ".join(header) + " |", "|" + "|".join("---" for _ in header) + "|"]
    out += ["| " + " | ".join(r) + " |" for r in rows]
    return "\n".join(out)


# --------------------------------------------------------------------------- filter library
def build_filters() -> list[tuple[str, str, Pred]]:
    """(family, name, predicate). Coarse round thresholds, monotone in one feature, at most two parameters each."""
    F: list[tuple[str, str, Pred]] = []

    def add(fam: str, name: str, p: Pred) -> None:
        F.append((fam, name, p))

    for v in (40, 50, 60, 70):
        add("scores", f"rev_score >= {v}", _ge("rev_score", v))
    for v in (45, 55, 65):
        add("scores", f"opp_score >= {v}", _ge("opp_score", v))
    for v in (0, 1, 2):
        add("edge", f"fv_low >= ask + {v}c", _ge("fv_low_gap_c", v))
    for v in (1, 3, 5):
        add("edge", f"undervalued >= {v}c", _ge("underv_c", v))
    for v in (0.6, 1.0, 1.5):
        add("edge", f"rr >= {v}", _ge("rr", v))
    add("flow", "CVD slope aligned", _gt("cvd_signed", 0))
    add("flow", "OBI aligned", _gt("obi_signed", 0))
    add("flow", "aggressor aligned", _gt("aggr_signed", 0))
    add("flow", "CVD+OBI aligned", lambda r: _ok(r["obi_signed"]) and r["cvd_signed"] > 0 and r["obi_signed"] > 0)
    add("flow", "any 2 of 3 aligned", lambda r: (r["cvd_signed"] > 0) + (_ok(r["obi_signed"]) and r["obi_signed"] > 0) + (r["aggr_signed"] > 0) >= 2)
    add("flow", "all 3 aligned", lambda r: _ok(r["obi_signed"]) and r["cvd_signed"] > 0 and r["obi_signed"] > 0 and r["aggr_signed"] > 0)
    for k in (5, 15, 30):
        add("contract", f"bid up over {k}s", _gt(f"bid_chg_{k}_c", 0))
        add("contract", f"bid up >=1c over {k}s", _ge(f"bid_chg_{k}_c", 1))
        add("contract", f"bid NOT falling over {k}s", _ge(f"bid_chg_{k}_c", 0))
    for k in (5, 15, 30, 60):
        add("btc", f"BTC with trade over {k}s", _gt(f"btc_mom_{k}_atr", 0))
    for k in (15, 30):
        for v in (0.25, 0.5):
            add("btc", f"BTC >= {v} ATR with trade over {k}s", _ge(f"btc_mom_{k}_atr", v))
    add("confirm", "CHoCH/BOS in direction", lambda r: bool(r.get("struct_event")))
    add("confirm", "CHoCH in direction", lambda r: r.get("struct_event") == "CHoCH")
    add("confirm", "sweep confirmed", lambda r: r.get("sweep_status") == "confirmed")
    for v in (0.0, 0.25, 0.5, 1.0):
        add("confirm", f"off swept extreme >= {v} ATR", _ge("off_extreme_atr", v))
    for v in (60, 120, 300):
        add("confirm", f"sweep age <= {v}s", _le("sweep_age_s", v))
    for v in (240, 300, 420, 540):
        add("time", f"time left >= {v}s", _ge("tau_s", v))
    for v in (300, 420, 540):
        add("time", f"time left <= {v}s", _le("tau_s", v))
    for v in (0.10, 0.20, 0.30, 0.40):
        add("price", f"ask >= {v:.2f}", _ge("ask", v))
    for v in (0.50, 0.60, 0.70, 0.80):
        add("price", f"ask <= {v:.2f}", _le("ask", v))
    add("price", "ask in [0.20, 0.70]", lambda r: 0.20 <= r["ask"] <= 0.70)
    add("price", "ask in [0.30, 0.70]", lambda r: 0.30 <= r["ask"] <= 0.70)
    for v in (0.0, 0.25, 0.5, 1.0):
        add("stop", f"invalidation >= {v} ATR away", _ge("inv_dist_atr", v))
    for v in (-1.0, 0.0, 0.5, 1.0):
        add("strike", f"side {v:+.1f} ATR in the money", _ge("dist_strike_atr", v))
    add("strike", "side within +-1.5 ATR of strike", lambda r: abs(r["dist_strike_atr"]) <= 1.5)
    add("liq", "spread <= 1c", _le("spread", 0.01))
    add("liq", "spread <= 2c", _le("spread", 0.02))
    add("liq", "ask depth >= 50", _ge("ask_depth", 50))
    add("regime", "regime not volatile", lambda r: r.get("regime") != "volatile")
    add("regime", "regime not range", lambda r: r.get("regime") != "range")
    add("regime", "ATR <= 4 bps", _le("atr_bps", 4.0))
    return F


# --------------------------------------------------------------------------- splitting
def assign_split(rows: Sequence[Row], split: Optional[float]) -> tuple[set[str], set[str], float]:
    """(IS windows, OOS windows, split time). Windows are ordered by close time and the split falls on a window boundary:
    default = the first 60% of the windows are in-sample; with an explicit `split` time every window that STARTS before it is."""
    wins = sorted({r["ticker"]: r["close_ts"] for r in rows}.items(), key=lambda kv: kv[1])
    if not wins:
        return set(), set(), 0.0
    if split is None:
        k = max(1, int(round(0.6 * len(wins))))
        ins = {t for t, _ in wins[:k]}
        cut = wins[k - 1][1]
    else:
        ins = {t for t, c in wins if c - WINDOW_S < split}
        cut = split
    return ins, {t for t, _ in wins} - ins, cut


def part_hours(windows: set[str], rows: Sequence[Row], start: float, end: float) -> float:
    """Wall-clock hours of recorded data covered by these market windows."""
    cl = {r["ticker"]: r["close_ts"] for r in rows}
    tot = 0.0
    for w in windows:
        c = cl[w]
        tot += max(0.0, min(c, end) - max(c - WINDOW_S, start))
    return tot / 3600.0


# --------------------------------------------------------------------------- feature correlations
def _rank(x: np.ndarray) -> np.ndarray:
    order = x.argsort(kind="mergesort")
    ranks = np.empty(len(x), dtype=float)
    ranks[order] = np.arange(len(x))
    # average ties
    vals, inv, cnt = np.unique(x, return_inverse=True, return_counts=True)
    sums = np.bincount(inv, weights=ranks)
    return (sums / cnt)[inv]


def spearman(x: np.ndarray, y: np.ndarray) -> Optional[float]:
    m = np.isfinite(x) & np.isfinite(y)
    if m.sum() < 30 or np.ptp(x[m]) == 0:
        return None
    rx, ry = _rank(x[m]), _rank(y[m])
    c = np.corrcoef(rx, ry)[0, 1]
    return None if not np.isfinite(c) else float(c)


NUMERIC = ["rev_score", "rev_raw", "rev_penalty", "opp_score", "rev_sweep", "rev_sr", "rev_structure", "rev_orderflow",
           "rev_volume_absorption", "rev_fvg", "rev_momentum", "fv_low_gap_c", "underv_c", "underv_pct", "net_upside_c",
           "net_upside_pct", "rr", "ask", "spread", "ask_depth", "tau_s", "dist_strike_atr", "atr_bps", "realized_vol",
           "cvd_signed", "obi_signed", "aggr_signed", "bid_chg_5_c", "bid_chg_15_c", "bid_chg_30_c", "mid_chg_15_c",
           "btc_mom_5_atr", "btc_mom_15_atr", "btc_mom_30_atr", "btc_mom_60_atr", "off_extreme_atr", "sweep_age_s",
           "sweep_quality", "struct_age_s", "inv_dist_atr", "target_dist_atr"]


def correlation_table(rows_is: Sequence[Row], rows_oos: Sequence[Row]) -> list[list[str]]:
    out = []
    for k in NUMERIC:
        res = []
        for rs in (rows_is, rows_oos):
            x = np.array([r.get(k, np.nan) if _ok(r.get(k)) else np.nan for r in rs], dtype=float)
            y = np.array([r["ret"] for r in rs], dtype=float)
            res.append(spearman(x, y))
        if res[0] is None and res[1] is None:
            continue
        same = res[0] is not None and res[1] is not None and res[0] * res[1] > 0
        out.append([k, "-" if res[0] is None else f"{res[0]:+.3f}", "-" if res[1] is None else f"{res[1]:+.3f}", "same sign" if same else ""])
    out.sort(key=lambda r: -abs(float(r[1])) if r[1] != "-" else 0)
    return out


# --------------------------------------------------------------------------- the shipped rules, evaluated offline
def settings_entry_preds(settings: Optional[Settings]) -> tuple[list[Pred], list[str]]:
    """Predicates reproducing the entry-timing gates configured in `settings.scanner` from the candidate columns, so the report can show
    what the shipped rules would have done. Only look-backs the study records are supported (bid 5/15/30 s, BTC 5/15/30/60 s)."""
    preds: list[Pred] = []
    desc: list[str] = []
    if settings is None:
        return preds, desc
    sc = settings.scanner
    if sc.contract_momentum_s > 0 and int(round(sc.contract_momentum_s)) in (5, 15, 30):
        k, mn = int(round(sc.contract_momentum_s)), sc.min_contract_momentum * 100.0
        preds.append(_ge(f"bid_chg_{k}_c", mn - 1e-9))
        desc.append(f"bid change over {k}s >= {mn:+.1f}c")
    if sc.btc_momentum_s > 0 and int(round(sc.btc_momentum_s)) in (5, 15, 30, 60):
        k = int(round(sc.btc_momentum_s))
        preds.append(_ge(f"btc_mom_{k}_atr", sc.min_btc_momentum_atr - 1e-9))
        desc.append(f"BTC over {k}s >= {sc.min_btc_momentum_atr:+.2f} ATR with the trade")
    if sc.require_flow_alignment:
        preds.append(_gt("obi_signed", sc.min_flow_obi))
        desc.append(f"book imbalance with the side > {sc.min_flow_obi:+.2f}")
    if sc.require_confirmed_reversal:
        preds.append(lambda r: bool(r.get("struct_event")) or (_ok(r.get("off_extreme_atr")) and r["off_extreme_atr"] >= sc.min_move_off_extreme_atr))
        desc.append(f"CHoCH/BOS or >= {sc.min_move_off_extreme_atr} ATR off the swept extreme")
    if sc.require_fv_low_above_ask:
        preds.append(_ge("fv_low_gap_c", sc.min_fv_low_edge * 100.0 - 1e-9))
        desc.append("fair-value low >= ask")
    if sc.min_invalidation_distance_atr > 0:
        preds.append(_ge("inv_dist_atr", sc.min_invalidation_distance_atr))
        desc.append(f"invalidation >= {sc.min_invalidation_distance_atr} ATR away")
    if sc.max_time_remaining_s > 0:
        preds.append(_le("tau_s", sc.max_time_remaining_s))
        desc.append(f"time left <= {sc.max_time_remaining_s:.0f}s")
    return preds, desc


def _other_gates_pass(r: Row) -> bool:
    """Every live gate except reversal / opportunity score passed (bookkeeping gates ignored)."""
    from backend.paper_trading.replay import gate_key

    keys = {gate_key(g) for g in str(r.get("fail_gates") or "").split(" | ") if g} - {"cooldown", "active_signal", "entry_timing"}
    return keys <= {"reversal", "opportunity"}


# --------------------------------------------------------------------------- the report
def apply(rows: Sequence[Row], preds: Sequence[Pred]) -> list[Row]:
    return [r for r in rows if all(p(r) for p in preds)]


def build_report(rows_all: list[Row], info: dict, settings: Optional[Settings], split: Optional[float] = None, top_k: int = 14) -> tuple[str, dict]:
    start, end = float(info.get("start", 0.0)), float(info.get("end", 0.0))
    n_total = len(rows_all)
    rows = [r for r in rows_all if r.get("filled") and r.get("resolved") and _ok(r.get("ret"))]
    notf = sum(1 for r in rows_all if not r.get("filled") and r.get("resolved"))
    unres = sum(1 for r in rows_all if not r.get("resolved"))
    ins_w, oos_w, cut = assign_split(rows, split)
    R_is = [r for r in rows if r["ticker"] in ins_w]
    R_oos = [r for r in rows if r["ticker"] in oos_w]
    h_is, h_oos = part_hours(ins_w, rows, start, end), part_hours(oos_w, rows, start, end)
    h_all = h_is + h_oos
    js: dict[str, Any] = {"candidates_total": n_total, "filled": len(rows), "not_filled": notf, "unresolved": unres,
                          "windows_is": len(ins_w), "windows_oos": len(oos_w), "split_ts": cut, "hours_is": h_is, "hours_oos": h_oos}
    md: list[str] = []
    md.append("# Entry study report\n")
    md.append(f"- candidates sampled every {info.get('sample_s')} s: **{n_total}** ({len(rows)} filled and resolved, {notf} not filled, {unres} unresolved at the end of the data)")
    md.append(f"- market windows: **{len(ins_w)} in-sample (IS)** ({h_is:.2f} h of data) / **{len(oos_w)} out-of-sample (OOS)** ({h_oos:.2f} h); split at epoch {cut:.0f}")
    if info.get("engine_trades_primary") is not None:
        md.append(f"- reference: a normal engine replay of the same data with the study's settings and the entry-timing gates switched off traded {info['engine_trades_primary']} times ({info.get('primary_policy')}), "
                  f"win rate {100 * (info.get('engine_win_rate') or 0):.0f}%, return on stake {100 * (info.get('engine_return_on_stake') or 0):+.1f}%, net P&L ${info.get('engine_net_pnl') or 0:.2f}")
    md.append("- the independent unit is the MARKET WINDOW (candidates inside one window share one BTC path). `cand ret` = mean return on stake over every candidate passing the filter, "
              "with a 90% cluster-bootstrap interval that resamples windows; `trades` = the candidates left after the scanner's own de-duplication (one open signal per market+side, "
              "90 s cooldown, one side per step) and `trade ret`, `win%`, `P&L $`, `PF`, `/h` are computed on those; `+25%b4-25%` = share of candidates that touched +25% net before -25% net within 180 s.\n")
    if len(ins_w) + len(oos_w) < 2:
        md.append("**Not enough market windows for an in-sample / out-of-sample comparison.**")
        return "\n".join(md), js

    def line(name: str, preds: Sequence[Pred]) -> tuple[list[str], Stat, Stat, Stat]:
        a, b, c = compute_stat(apply(R_is, preds), h_is), compute_stat(apply(R_oos, preds), h_oos), compute_stat(apply(rows, preds), h_all)
        return [name] + a.row() + b.row(), a, b, c

    hdr = ["filter"] + [f"IS {c}" for c in STAT_COLS] + [f"OOS {c}" for c in STAT_COLS]
    md.append("## 1. Baselines\n")
    r_all, a_all, b_all, _ = line("ALL candidates (no gates)", [])
    r_pre, a_pre, b_pre, _ = line("pre-study gates (reversal >= 40, opportunity >= 45, all other gates)",
                                  [_other_gates_pass, _ge("rev_score", 40.0), _ge("opp_score", 45.0)])
    r_live, a_live, b_live, _ = line("score gates + other gates as configured at collection time (pass_live_gates)", [lambda r: bool(r["pass_live_gates"])])
    ep, ed = settings_entry_preds(settings)
    brows = [r_all, r_pre, r_live]
    if ep:
        r_ship, a_ship, b_ship, _ = line("shipped: configured gates + " + " + ".join(ed), [lambda r: bool(r["pass_live_gates"])] + ep)
        brows.append(r_ship)
        js["baseline_shipped"] = {"is": a_ship.__dict__, "oos": b_ship.__dict__, "rules": ed}
    md.append(md_table(hdr, brows) + "\n")
    js["baseline_all"] = {"is": a_all.__dict__, "oos": b_all.__dict__}
    js["baseline_pre_study"] = {"is": a_pre.__dict__, "oos": b_pre.__dict__}
    js["baseline_live"] = {"is": a_live.__dict__, "oos": b_live.__dict__}

    from collections import Counter

    cnt = Counter(r["exit_reason"] for r in rows)
    ex_rows = []
    for k, v in cnt.most_common():
        rs = [r["ret"] for r in rows if r["exit_reason"] == k]
        ex_rows.append([k, str(v), f"{100 * np.mean(rs):+.1f}%", f"{100 * np.mean([r['pnl'] > 0 for r in rows if r['exit_reason'] == k]):.0f}%"])
    md.append("Exit reasons of all filled candidates (current exit rules):\n")
    md.append(md_table(["exit reason", "candidates", "mean ret", "win%"], ex_rows) + "\n")

    # --- single filters
    single: list[tuple[str, str, Pred, Stat, Stat]] = []
    srows: list[list[str]] = []
    for fam, name, p in build_filters():
        rw, a, b, _ = line(name, [p])
        single.append((fam, name, p, a, b))
        srows.append([fam, *rw])
    md.append("## 2. Single filters (each applied alone to ALL candidates)\n")
    md.append("Rows with fewer than ~10 trades or fewer than 4 windows are anecdotes, not evidence. A rule is only interesting if BOTH halves beat the baseline.\n")
    md.append(md_table(["family"] + hdr, srows) + "\n")
    js["single"] = [{"family": f, "name": n, "is": a.__dict__, "oos": b.__dict__} for f, n, _, a, b in single]

    md.append("## 3. Which raw features rank with the return on stake? (Spearman, per candidate)\n")
    md.append("Candidates within a window are correlated, so |rho| < 0.1 is noise; only a feature whose sign agrees in both halves is interesting.\n")
    md.append(md_table(["feature", "rho IS", "rho OOS", ""], correlation_table(R_is, R_oos)) + "\n")

    # --- combination search on IS only
    base_is = a_all.cand_ret if a_all.cand_ret is not None else -1.0
    pool = [x for x in single if x[3].n_cand >= MIN_CAND_FOR_SEARCH and x[3].cand_windows >= MIN_WINDOWS_FOR_SEARCH
            and x[3].cand_ret is not None and x[3].cand_ret > base_is]
    pool.sort(key=lambda x: -(x[3].cand_ret or -9))
    pool = pool[:top_k]
    combos: list[tuple[float, str, list[Pred], int]] = []
    for kk in (1, 2, 3, 4):
        for sub in itertools.combinations(pool, kk):
            fams = [x[0] for x in sub]
            if len(set(fams)) < len(fams):
                continue  # at most one rule per family: few parameters, no redundant thresholds
            preds = [x[2] for x in sub]
            sel = apply(R_is, preds)
            if len(sel) < MIN_CAND_FOR_SEARCH or len({r["ticker"] for r in sel}) < MIN_WINDOWS_FOR_SEARCH:
                continue
            st = compute_stat(sel, h_is)
            if st.cand_lo is None:
                continue
            combos.append((st.cand_lo, " AND ".join(x[1] for x in sub), preds, kk))  # ranked by the pessimistic end of the IS interval
    combos.sort(key=lambda x: -x[0])
    crow: list[list[str]] = []
    chosen = []
    for _, name, preds, kk in combos[:15]:
        rw, a2, b2, _ = line(name, preds)
        crow.append([str(kk)] + rw)
        chosen.append({"name": name, "k": kk, "is": a2.__dict__, "oos": b2.__dict__})
    md.append("## 4. Combinations (searched on IN-SAMPLE only; at most one rule per family, at most 4 rules)\n")
    md.append(f"Pool = the {len(pool)} single filters with >= {MIN_CAND_FOR_SEARCH} IS candidates in >= {MIN_WINDOWS_FOR_SEARCH} IS windows that beat the unfiltered IS mean. "
              "Ranked by the LOWER end of the IS 90% interval (penalises small / lucky samples). The OOS columns are the honest check.\n")
    md.append(md_table(["k"] + hdr, crow) + "\n")
    js["combos"] = chosen

    best = None
    for ch in chosen:
        o = ch["oos"]
        if o["n_cand"] >= 15 and (o["cand_ret"] or -9) > 0:
            best = ch
            break
    if best is None and chosen:
        best = chosen[0]
    if best is not None:
        md.append(f"## 5. Per-window results of the leading combination: {best['name']}\n")
        name_to = {n: p for _, n, p, _, _ in single}
        preds = [name_to[x] for x in best["name"].split(" AND ")]
        sel = apply(rows, preds)
        tr = dedupe(sel)
        wr: dict[str, list] = {}
        for r in tr:
            a = wr.setdefault(r["ticker"], [0, 0.0, 0.0, 0])
            a[0] += 1
            a[1] += r["pnl"]
            a[2] += r["ret"]
            a[3] += 1 if r["pnl"] > 0 else 0
        cw: dict[str, list] = {}
        for r in sel:
            cw.setdefault(r["ticker"], []).append(r["ret"])
        rws = []
        seen: set[str] = set()
        for r in sorted(rows, key=lambda r: r["close_ts"]):
            if r["ticker"] in seen:
                continue
            seen.add(r["ticker"])
            v = wr.get(r["ticker"])
            c = cw.get(r["ticker"])
            rws.append([r["ticker"], "IS" if r["ticker"] in ins_w else "OOS", str(len(c) if c else 0),
                        "-" if not c else f"{100 * np.mean(c):+.1f}%", "0" if not v else str(v[0]), "-" if not v else f"{v[3]}/{v[0]}",
                        "-" if not v else f"{100 * v[2] / v[0]:+.1f}%", "-" if not v else f"{v[1]:+.2f}"])
        md.append(md_table(["window", "part", "cand", "cand ret", "trades", "wins", "trade ret", "P&L $"], rws) + "\n")
        js["leading_combo"] = best
    return "\n".join(md), js
