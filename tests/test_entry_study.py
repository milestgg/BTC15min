"""Entry study tool (backend/research): candidate collection on a short recorded mock session, analysis helpers, CLI."""

import json
import math
import time
from pathlib import Path

import pytest

from backend.core.config import load_settings
from backend.research import entry_analysis as ea
from backend.research.entry_study import collect_candidates, main as study_main, read_candidates, write_candidates
from backend.storage.parquet_recorder import RawEventRecorder
from tests.engine_helpers import make_settings, make_tmpdir, rm


BASE = 1_800_000_000 // 900 * 900
OFFSET = -23.0  # official BRTI = synthetic Coinbase price + OFFSET


def _write_session(root: str, seed: int = 5, t_start: float = BASE - 400, t_end: float = BASE + 760) -> None:
    """A short RECORDED session in the real raw-event layout (one market of 15 min, 1 s official prints, trades, books, a settlement),
    produced by a random walk. Replays through the same engine code as data/raw."""
    import random
    from dataclasses import asdict

    from tests.engine_helpers import mk_btc_book, mk_kbook, mk_market

    rnd = random.Random(seed)
    rec = RawEventRecorder(root, flush_every_s=0.5, background=False)
    px = 100_000.0
    mk = mk_market(BASE, None)
    strike = None
    t = float(t_start)
    p_up = 0.5
    while t <= t_end:
        px += rnd.gauss(0, 3.0)
        off = round(px + OFFSET, 2)
        if t == t_start:
            strike = off
            mk = mk_market(BASE, strike)
            rec.record("kalshi_market", t, {**asdict(mk), "ts": t})
        rec.record("brti_spot", t, {"t": t, "value": off, "ts": t})
        rec.record("btc_trade", t, {"ts": t, "price": round(px, 2), "size": 0.05, "side": "buy" if rnd.random() < 0.5 else "sell", "trade_id": f"t{int(t)}"})
        rec.record("btc_trade", t + 0.4, {"ts": t + 0.4, "price": round(px, 2), "size": 0.05, "side": "sell" if rnd.random() < 0.5 else "buy", "trade_id": f"u{int(t)}"})
        if int(t) % 2 == 0:
            b = mk_btc_book(t, px)
            rec.record("btc_book", t, {"ts": t, "bids": b.bids, "asks": b.asks, "sequence": 1, "valid": True})
        if t < mk.close_ts - 1:
            tau = max(mk.close_ts - t, 1.0)
            z = (off - strike) / (3.0 * tau ** 0.5)
            p_up = min(0.88, max(0.12, 0.5 * (1.0 + math.erf(z / 2 ** 0.5))))
            kb = mk_kbook(mk.ticker, t, round(p_up - 0.02, 2), round(p_up + 0.02, 2), 500.0)
            rec.record("kalshi_book", t, {"ts": t, "ticker": mk.ticker, "yes_bids": kb.yes_bids, "no_bids": kb.no_bids, "seq": int(t), "valid": True})
        t += 1.0
    rec.record("kalshi_settlement", mk.close_ts + 5, {"ts": mk.close_ts + 5, "ticker": mk.ticker, "expiration_value": round(px + OFFSET, 2), "result": "yes"})
    rec.close()


@pytest.fixture(scope="module")
def session():
    tmp = make_tmpdir()
    _write_session(f"{tmp}/raw")
    yield tmp, BASE - 370.0, BASE + 750.0
    rm(tmp)


def _settings(tmp: str):
    # loose sanity so the short synthetic session yields candidates; the engine's own signals are irrelevant here
    return make_settings(tmp, scanner={"min_time_remaining_s": 60.0, "max_spread": 0.20})


def test_collect_candidates_on_mock_session(session):
    tmp, t0, t1 = session
    rows, info = collect_candidates(_settings(tmp), f"{tmp}/raw", t0, t1, sample_s=2.0, warmup_s=30.0)
    assert info["events"] > 0 and info["ticks"] > 0 and info["candidates"] == len(rows)
    assert rows, "a mock session with a priced market must produce candidates"
    r = rows[0]
    for k in ("sid", "ts", "ticker", "side", "ask", "spread", "tau_s", "rev_score", "opp_score", "fv", "fv_low", "fv_high", "underv_c",
              "net_upside_c", "rr", "cvd_signed", "obi_signed", "aggr_signed", "bid_chg_5_c", "bid_chg_15_c", "bid_chg_30_c",
              "btc_mom_5_atr", "btc_mom_60_atr", "struct_event", "sweep_age_s", "off_extreme_atr", "inv_dist_atr", "setup_type",
              "rev_sweep", "rev_orderflow", "comp_reversal", "filled", "resolved", "pnl", "ret", "exit_reason", "hold_s",
              "peak_gain_pct", "label", "pass_live_gates"):
        assert k in r, k
    assert {x["side"] for x in rows} <= {"UP", "DOWN"}
    assert all(0.03 <= x["ask"] <= 0.90 and x["spread"] <= 0.20 + 1e-9 and x["tau_s"] >= 60.0 for x in rows)
    # grid: at most one candidate per side per bucket
    assert len({(int(x["ts"] // 2.0), x["side"]) for x in rows}) == len(rows)
    # outcomes: filled trades have a pnl and a return on stake; not filled ones are NaN
    for x in rows:
        if x["filled"]:
            assert math.isfinite(x["pnl"]) and math.isfinite(x["ret"]) and x["stake"] > 0
        else:
            assert math.isnan(x["pnl"])
    assert any(x["filled"] for x in rows)
    assert all(x["label"] in (1.0, 0.0, -1.0) or math.isnan(x["label"]) for x in rows)


def test_collect_is_deterministic_and_does_not_change_the_engine(session):
    tmp, t0, t1 = session
    a, info_a = collect_candidates(_settings(tmp), f"{tmp}/raw", t0, t1, 2.0, 30.0)
    b, info_b = collect_candidates(_settings(tmp), f"{tmp}/raw", t0, t1, 2.0, 30.0)
    assert [(x["ts"], x["side"], x["pnl"] if x["filled"] else None) for x in a] == [(x["ts"], x["side"], x["pnl"] if x["filled"] else None) for x in b]
    from backend.paper_trading.replay import replay_from_disk

    plain = replay_from_disk(_settings(tmp), f"{tmp}/raw", t0, t1, warmup_s=30.0)
    assert info_a["engine_signals"] == len(plain.signals)  # the collector only observes
    assert info_a["engine_trades_primary"] == plain.metrics["executable_trades"]


def test_candidate_trade_matches_papertrader_semantics(session):
    """A candidate's outcome is produced by the real PaperTrader: exit reasons come from the engine's exit vocabulary."""
    tmp, t0, t1 = session
    rows, _ = collect_candidates(_settings(tmp), f"{tmp}/raw", t0, t1, 2.0, 30.0)
    vocab = {"stop_loss", "invalidation", "reversal_decay", "orderflow_flip", "max_hold", "expiry", "breakeven_stop", "trailing_take_profit",
             "held_to_settlement", "expiry_settlement", "settled_no_exit", "take_profit", "target_bid", "btc_target", "edge_lost",
             "not_filled", "pending", "open", "take_profit_trim", "take_profit_runner"}
    assert {x["exit_reason"] for x in rows} <= vocab
    for x in rows:
        if x["filled"]:
            assert x["hold_s"] >= 0 and x["qty"] > 0
            assert x["ret"] == pytest.approx(x["pnl"] / x["stake"])


def test_write_read_roundtrip_and_cli(session):
    tmp, t0, t1 = session
    tmp_path = Path(make_tmpdir())
    rows, info = collect_candidates(_settings(tmp), f"{tmp}/raw", t0, t1, 2.0, 30.0)
    out = tmp_path / "study"
    paths = write_candidates(rows, out)
    assert (out / "candidates.csv").exists() and (out / "candidates.parquet").exists() and len(paths) == 2
    back = read_candidates(out / "candidates.parquet")
    assert len(back) == len(rows) and back[0]["sid"] == rows[0]["sid"]
    # CLI with --reuse (no replay): writes the summary files
    (out / "run_info.json").write_text(json.dumps(info, default=str), encoding="utf-8")
    cfg = tmp_path / "s.yaml"
    cfg.write_text("scanner: {min_time_remaining_s: 30}\n", encoding="utf-8")
    code = study_main(["--data", f"{tmp}/raw", "--start", str(t0), "--end", str(t1), "--out", str(out), "--reuse", "--config", str(cfg)])
    assert code == 0
    md = (out / "summary.md").read_text(encoding="utf-8")
    assert "Entry study report" in md and "Not enough market windows" in md  # the synthetic session holds a single market window
    js = json.loads((out / "summary.json").read_text(encoding="utf-8"))
    assert js["candidates_total"] == len(rows)


# ------------------------------------------------------------------ analysis helpers (synthetic rows)
def _row(ts, ticker, side, ret, pnl=None, exit_ts=None, opp=50.0, close=1000.0, **kw):
    r = {"ts": ts, "ticker": ticker, "side": side, "ret": ret, "pnl": ret if pnl is None else pnl, "exit_ts": ts + 30 if exit_ts is None else exit_ts,
         "opp_score": opp, "close_ts": close, "label": 1.0 if ret > 0 else 0.0, "filled": True, "resolved": True, "pass_live_gates": False,
         "exit_reason": "x", "ask": 0.5, "obi_signed": 0.1, "cvd_signed": 0.1, "aggr_signed": 0.1, "dist_strike_atr": 0.0}
    r.update(kw)
    return r


def test_dedupe_matches_scanner_rules():
    rows = [
        _row(0, "A", "UP", 0.1, opp=60), _row(0, "A", "DOWN", 0.2, opp=70),  # same step: only the higher-opportunity side
        _row(5, "A", "DOWN", 0.1, opp=60),  # DOWN is still open (exit_ts 30) -> blocked
        _row(5, "A", "UP", 0.3, opp=60),  # UP never opened: allowed
        _row(40, "A", "DOWN", 0.1, opp=60),  # DOWN trade ended but its 90 s cooldown (from ts 0) is not over -> blocked
        _row(100, "A", "DOWN", -0.3, opp=60),  # allowed again
        _row(200, "B", "UP", 0.4, opp=60),  # another market: independent
    ]
    out = ea.dedupe(rows)
    assert [(r["ts"], r["ticker"], r["side"]) for r in out] == [(0, "A", "DOWN"), (5, "A", "UP"), (100, "A", "DOWN"), (200, "B", "UP")]


def test_split_on_window_boundary_and_hours():
    rows = []
    for i in range(10):
        close = 1000.0 + 900 * i
        rows.append(_row(close - 500, f"W{i}", "UP", 0.0, close=close))
    ins, oos, cut = ea.assign_split(rows, None)
    assert len(ins) == 6 and len(oos) == 4 and ins.isdisjoint(oos)
    assert ins == {f"W{i}" for i in range(6)}
    ins2, oos2, _ = ea.assign_split(rows, 1000.0 + 900 * 3)  # windows starting before the split time are in-sample
    assert ins2 == {f"W{i}" for i in range(4)}
    hours = ea.part_hours(ins, rows, 1000.0 - 900, 1000.0 + 900 * 10)
    assert hours == pytest.approx(6 * 900 / 3600)


def test_stat_and_cluster_ci():
    rows = []
    for w in range(6):
        for k in range(5):
            rows.append(_row(w * 1000 + k * 100, f"W{w}", "UP", 0.1 if w % 2 == 0 else -0.1, close=w * 1000 + 900))
    st = ea.compute_stat(rows, hours=1.0)
    assert st.n_cand == 30 and st.cand_ret == pytest.approx(0.0, abs=1e-9) and st.cand_windows == 6
    assert st.cand_lo is not None and st.cand_lo < 0 < st.cand_hi  # no evidence either way
    assert st.n == len(ea.dedupe(rows)) and st.per_hour == pytest.approx(st.n)
    assert st.label_rate == pytest.approx(0.5)
    assert ea.compute_stat([], 1.0).n == 0
    # all-winning windows -> interval strictly above zero
    good = [_row(w * 1000 + k * 100, f"W{w}", "UP", 0.2, close=w * 1000 + 900) for w in range(6) for k in range(3)]
    assert ea.compute_stat(good, 1.0).cand_lo > 0


def test_spearman_and_filter_library():
    import numpy as np

    x = np.arange(100, dtype=float)
    assert ea.spearman(x, x * 2) == pytest.approx(1.0)
    assert ea.spearman(x, -x) == pytest.approx(-1.0)
    assert ea.spearman(np.ones(100), x) is None
    names = {n for _, n, _ in ea.build_filters()}
    assert {"fv_low >= ask + 0c", "CVD slope aligned", "bid up over 5s", "CHoCH/BOS in direction", "invalidation >= 0.5 ATR away", "sweep age <= 120s"} <= names
    r = _row(0, "A", "UP", 0.1, fv_low_gap_c=1.5, bid_chg_5_c=0.0, struct_event="BOS", inv_dist_atr=0.7)
    flt = {n: p for _, n, p in ea.build_filters()}
    assert flt["fv_low >= ask + 1c"](r) and not flt["fv_low >= ask + 2c"](r)
    assert not flt["bid up over 5s"](r) and flt["bid NOT falling over 5s"](r)
    assert flt["CHoCH/BOS in direction"](r) and not flt["CHoCH in direction"](r)
    assert flt["invalidation >= 0.5 ATR away"](r) and not flt["invalidation >= 1.0 ATR away"](r)
    nan = _row(0, "A", "UP", 0.1, bid_chg_5_c=float("nan"))
    assert not flt["bid NOT falling over 5s"](nan)  # missing data never passes a rule


def test_build_report_runs_on_synthetic_rows_and_flags_no_edge():
    import random

    rnd = random.Random(3)
    rows = []
    for w in range(10):
        close = 900.0 * (w + 1)
        for k in range(60):
            side = "UP" if k % 2 == 0 else "DOWN"
            ret = rnd.gauss(-0.08, 0.2)
            rows.append(_row(close - 700 + k * 5.0, f"W{w}", side, ret, close=close, rev_score=rnd.uniform(0, 60), bid_chg_5_c=rnd.uniform(-3, 3),
                             fv_low_gap_c=rnd.uniform(-5, 3), rr=rnd.uniform(0, 2), tau_s=400.0, spread=0.01, ask_depth=100.0, atr_bps=6.0,
                             regime="range", sweep_status="confirmed", sweep_age_s=50.0, struct_event="", off_extreme_atr=0.4,
                             inv_dist_atr=0.8, btc_mom_5_atr=0.0, btc_mom_15_atr=0.0, btc_mom_30_atr=0.0, btc_mom_60_atr=0.0,
                             bid_chg_15_c=0.0, bid_chg_30_c=0.0, mid_chg_15_c=0.0, underv_c=1.0, rev_raw=10.0, rev_penalty=0.0))
    md, js = ea.build_report(rows, {"start": 0.0, "end": 9000.0, "sample_s": 5}, None, None)
    assert "## 1. Baselines" in md and "## 2. Single filters" in md and "## 4. Combinations" in md and "Spearman" in md
    assert js["windows_is"] == 6 and js["windows_oos"] == 4 and js["filled"] == len(rows)
    # pure noise with a negative mean: no combination may look significantly positive out of sample
    for c in js["combos"]:
        lo = c["oos"].get("cand_lo")
        assert lo is None or lo < 0.05
