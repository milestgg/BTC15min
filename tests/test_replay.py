import asyncio
import time

import pytest

from backend.api.engine import Engine
from backend.core.config import load_settings
from backend.paper_trading.replay import (
    comparison_table, parse_override, replay_from_disk, run_comparison, main as replay_main,
)
from backend.storage.parquet_recorder import RawEventRecorder, iter_raw_events
from tests.engine_helpers import make_tmpdir, rm, make_settings


def test_parse_override():
    assert parse_override("reversal.enabled.fvg=false") == {"reversal": {"enabled": {"fvg": False}}}
    assert parse_override("scanner.min_reversal_score=55, paper.quantity=3") == {
        "scanner": {"min_reversal_score": 55}, "paper": {"quantity": 3}}
    assert parse_override("liquidity.timeframes=[15,60]")["liquidity"]["timeframes"] == [15, 60]
    with pytest.raises(ValueError):
        parse_override("nokey")


async def _record_mock_session(tmp: str, seconds: float) -> None:
    s = make_settings(tmp, app={"record_raw_events": True, "engine_tick_ms": 250})
    rec = RawEventRecorder(f"{tmp}/raw", flush_every_s=0.5)
    eng = Engine(s, recorder=rec)
    eng.hub.add_event_listener(rec.as_listener())
    await eng.start()
    await asyncio.sleep(seconds)
    await eng.stop()  # closes the recorder (final flush)


def test_record_mock_session_and_replay():
    tmp = make_tmpdir()
    try:
        t0 = time.time() - 1
        asyncio.run(_record_mock_session(tmp, 6.0))
        t1 = time.time() + 1
        events = list(iter_raw_events(f"{tmp}/raw", t0, t1))
        kinds = {k for _, k, _ in events}
        assert {"btc_trade", "kalshi_market", "kalshi_book"} <= kinds
        ts = [e[0] for e in events]
        assert ts == sorted(ts)

        settings = make_settings(tmp)
        res = replay_from_disk(settings, f"{tmp}/raw", t0, t1, warmup_s=0.0)
        assert res.events == len(events)
        assert res.ticks > 0
        assert res.metrics["total_signals"] == len(res.signals)
        assert "win_rate" in res.metrics and "by_setup_type" in res.metrics

        dg = res.diagnostics
        assert {"events_by_kind", "ticks", "data_ok_frac", "top_data_fail_reasons", "markets_seen",
                "seconds_with_strike_market", "sides", "ticks_all_gates_passed"} <= set(dg)
        assert dg["events_total"] == res.events == sum(dg["events_by_kind"].values())
        assert 0 < dg["ticks"] <= res.ticks and dg["ticks_data_ok"] <= dg["ticks"]
        assert dg["scanned_ticks"] <= dg["ticks_data_ok"]
        assert dg["markets_seen"] >= 1 and len(dg["top_data_fail_reasons"]) <= 3
        assert set(dg["sides"]) == {"UP", "DOWN"}
        assert dg["ticks_all_gates_passed"] >= dg["ticks_with_new_signal"]
        from backend.paper_trading.replay import GATE_KEYS, gate_key, normalize_reason
        for s_ in dg["sides"].values():
            assert set(s_["gate_fail_frac"]) == set(GATE_KEYS) == set(s_["all_but_gate_passed_frac"])
        assert gate_key("cooldown: 12s left since last UP signal") == "cooldown"
        assert gate_key("entry ask 0.990 outside [0.10, 0.90]") == "price_range"
        assert gate_key("weird") == "other"
        assert normalize_reason("stale 3.2s > 2s") == "stale #s > #s"

        # deterministic: replaying the same recording twice gives identical results
        res2 = replay_from_disk(settings, f"{tmp}/raw", t0, t1, warmup_s=0.0)
        assert (res2.events, res2.ticks, res2.priced_ticks) == (res.events, res.ticks, res.priced_ticks)

        cmp = run_comparison(
            settings, [("reversal.enabled.fvg=false", parse_override("reversal.enabled.fvg=false"))],
            lambda: iter_raw_events(f"{tmp}/raw", t0, t1), t0, t1,
        )
        assert [r.label for r in cmp] == ["baseline", "reversal.enabled.fvg=false"]
        table = comparison_table(cmp)
        assert "baseline" in table and "reversal.enabled.fvg=false" in table
    finally:
        rm(tmp)


def test_replay_cli_no_data_returns_2(capsys):
    tmp = make_tmpdir()
    try:
        rc = replay_main(["--start", "2026-01-01T00:00:00", "--end", "2026-01-01T00:10:00", "--data", f"{tmp}/none"])
        assert rc == 2
    finally:
        rm(tmp)


def test_replay_profiles_policy_table_and_json_out(capsys):
    import json

    tmp = make_tmpdir()
    try:
        t0 = time.time() - 1
        asyncio.run(_record_mock_session(tmp, 5.0))
        t1 = time.time() + 1
        pa, pb = f"{tmp}/pa.yaml", f"{tmp}/pb.yaml"
        open(pa, "w", encoding="utf-8").write("label: loose\nscanner:\n  min_reversal_score: 0\n  min_opportunity_score: 0\n")
        open(pb, "w", encoding="utf-8").write(
            "scanner:\n  min_reversal_score: 99\npaper:\n  primary_policy: a\n  exit_policies:\n    - {name: a, tp_pct: 0.2}\n    - {name: b, tp_pct: 0.5, trim_fraction: 0.5, runner_tp_pct: 0.9, runner_breakeven_stop: true}\n"
        )
        out_json = f"{tmp}/out.json"
        sqlite_before = __import__("os").path.exists("data/btc_edge.sqlite") and __import__("os").path.getmtime("data/btc_edge.sqlite")
        # the temp settings (sqlite under tmp) are used via --config so the live DB can never be touched
        import yaml
        cfg = f"{tmp}/cfg.yaml"
        open(cfg, "w", encoding="utf-8").write(yaml.safe_dump({"app": {"data_mode": "mock", "sqlite_path": f"{tmp}/t.sqlite", "data_dir": tmp, "record_raw_events": False}}))
        rc = replay_main(["--start", str(t0), "--end", str(t1), "--data", f"{tmp}/raw", "--warmup", "0", "--config", cfg,
                          "--profile", pa, "--profile", pb, "--json-out", out_json])
        assert rc == 0
        text = capsys.readouterr().out
        assert "loose" in text and "pb" in text and "full40" in text and "avg_peak%" in text
        rows = json.loads(open(out_json, encoding="utf-8").read())["rows"]
        assert {r["run"] for r in rows} == {"loose", "pb"}
        assert {r["policy"] for r in rows if r["run"] == "pb"} == {"a", "b"}
        assert {r["policy"] for r in rows if r["run"] == "loose"} == {"full40", "full60", "full80", "trim40_run80"}
        assert "== diagnostics [loose] ==" in text and "ticks with every gate passed" in text
        dj = json.loads(open(out_json, encoding="utf-8").read())["diagnostics"]
        assert set(dj) == {"loose", "pb"} and dj["loose"]["ticks"] > 0
        assert all("peak_ge_100" in r and "win_rate" in r for r in rows)
        if sqlite_before:
            assert __import__("os").path.getmtime("data/btc_edge.sqlite") == sqlite_before
        # --db pointing at the configured live path is refused
        with pytest.raises(SystemExit):
            replay_main(["--start", str(t0), "--end", str(t1), "--data", f"{tmp}/raw", "--config", cfg, "--db", f"{tmp}/t.sqlite"])
    finally:
        rm(tmp)
