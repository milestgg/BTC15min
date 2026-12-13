import sqlite3

import pytest

from backend.core.config import Settings
from backend.core.models import ExitAlert, KalshiBook, KalshiMarket, PaperTrade, Signal
from backend.paper_trading.metrics import compare_policies, full_metrics
from backend.paper_trading.simulator import PaperTrader
from backend.pricing.execution import take_profit_bid
from backend.pricing.fees import kalshi_fee, make_fee_fn
from backend.storage.sqlite_store import SqliteStore
from tests.engine_helpers import make_tmpdir, rm

S = Settings().merged({"paper": {"execution_delay_ms": 0}, "exits": {"trailing_enabled": False}})  # fixed take-profits (trailing has its own tests)
T0 = 1_000_000.0
CLOSE = T0 + 480.0
FEE = make_fee_fn(S.kalshi, 1.0)
ENTRY, ENTRY_FEE_PC = 0.06, 0.004  # 10 x 0.06: fee ceil(3.948c) = 4c


def mk(close=CLOSE):
    return KalshiMarket(ticker="KX-1", event_ticker="E", series_ticker="S", title="t", open_ts=close - 900, close_ts=close,
                        expected_expiration_ts=None, strike=50000.0, strike_type="greater_or_equal", status="active")


def book(bid=0.05, ask=0.06, bid_size=50):
    return KalshiBook("KX-1", T0, yes_bids=[(bid, bid_size)], no_bids=[(round(1 - ask, 3), 50)])


def sig(sid="s1", ask=ENTRY):
    return Signal(id=sid, ts=T0, ticker="KX-1", direction="UP", setup_type="combined", btc_price=49960.0, strike=50000.0, tau_s=480.0,
                  entry_ask=ask, fair_value=0.1, undervaluation=0.04, bull_score=80, bear_score=10, reversal_score=80,
                  opportunity_score=85.0, btc_target=50030.0, btc_invalidation=49925.0, projected_exit_bid=0.5,
                  invalidation_bid=0.01, net_profit_est=0.2, downside_est=0.1, risk_reward=2.0, max_hold_s=120.0)


def level(pct, qty):
    return take_profit_bid(ENTRY, ENTRY_FEE_PC, qty, pct, FEE)


def open_all(settings=S, ask=ENTRY):
    pt = PaperTrader(settings)
    pt.on_signal(sig(ask=ask), T0)
    pt.on_tick(T0 + 1, book(ask=ask), mk())
    return pt


def by(pt):
    return {t.policy: t for t in pt.all_trades()}


def test_one_trade_per_policy_same_entry_fill():
    pt = open_all()
    ts = by(pt)
    assert set(ts) == {"full40", "full60", "full80", "trim40_run80"}
    assert all(t.status == "open" and t.entry_price == pytest.approx(0.06) and t.entry_fee == pytest.approx(0.04) for t in ts.values())


def test_worked_levels_for_6c_entry():
    assert level(0.40, 10) == pytest.approx(0.097)
    assert level(0.40, 5) < level(0.60, 10) < level(0.80, 10)
    be = level(0.0, 5)
    assert be > ENTRY + ENTRY_FEE_PC  # breakeven needs to clear the exit fee too
    assert be - ENTRY - ENTRY_FEE_PC - kalshi_fee(be, 5) / 5 >= -1e-9


def test_full_policies_exit_at_their_own_levels():
    pt = open_all()
    t40, t60, t80 = level(0.40, 10), level(0.60, 10), level(0.80, 10)
    pt.on_tick(T0 + 2, book(bid=round(t40 - 0.001, 3)), mk())
    assert all(t.status == "open" for t in pt.all_trades())
    pt.on_tick(T0 + 3, book(bid=t40), mk())
    ts = by(pt)
    assert ts["full40"].status == "closed" and ts["full40"].exit_reason == "take_profit"
    assert ts["full40"].pnl == pytest.approx((t40 - 0.06) * 10 - 0.04 - kalshi_fee(t40, 10))
    assert ts["full60"].status == ts["full80"].status == "open"
    pt.on_tick(T0 + 4, book(bid=t60), mk())
    assert by(pt)["full60"].status == "closed" and by(pt)["full80"].status == "open"
    pt.on_tick(T0 + 5, book(bid=t80), mk())
    t = by(pt)["full80"]
    assert t.status == "closed" and t.exit_price == pytest.approx(t80)
    assert t.peak_gain_pct is not None and t.peak_gain_pct >= 0.80 - 0.02
    assert t.exits and t.exits[0]["qty"] == 10 and t.exits[0]["reason"] == "take_profit"


def test_trim_sells_half_then_runner_takes_profit():
    pt = open_all()
    tp1, tp2 = level(0.40, 5), level(0.80, 5)
    pt.on_tick(T0 + 2, book(bid=tp1), mk())
    t = by(pt)["trim40_run80"]
    assert t.status == "open" and len(t.exits) == 1
    e = t.exits[0]
    assert e["qty"] == 5 and e["reason"] == "take_profit_trim" and e["avg_price"] == pytest.approx(tp1)
    assert e["fee"] == pytest.approx(kalshi_fee(tp1, 5))  # per-order cent rounding on the partial
    pt.on_tick(T0 + 3, book(bid=0.12), mk())  # between breakeven and runner target: hold
    assert by(pt)["trim40_run80"].status == "open"
    pt.on_tick(T0 + 4, book(bid=tp2), mk())
    t = by(pt)["trim40_run80"]
    assert t.status == "closed" and t.exit_reason == "take_profit_runner" and len(t.exits) == 2
    assert t.exit_price == pytest.approx((5 * tp1 + 5 * tp2) / 10)
    fees = kalshi_fee(tp1, 5) + kalshi_fee(tp2, 5)
    assert t.exit_fee == pytest.approx(fees)
    assert t.pnl == pytest.approx((5 * tp1 + 5 * tp2) - 10 * 0.06 - 0.04 - fees)


def test_trim_runner_breakeven_stop():
    pt = open_all()
    pt.on_tick(T0 + 2, book(bid=level(0.40, 5)), mk())
    be = level(0.0, 5)
    pt.on_tick(T0 + 3, book(bid=round(be + 0.01, 3)), mk())
    assert by(pt)["trim40_run80"].status == "open"
    pt.on_tick(T0 + 4, book(bid=be), mk())
    t = by(pt)["trim40_run80"]
    assert t.status == "closed" and t.exit_reason == "breakeven_stop"
    # runner leg nets >= 0 after fees on its own half, so total pnl is the (positive) trim profit
    assert t.pnl > 0


def test_defensive_alert_closes_all_profit_alert_does_not():
    pt = open_all()
    pt.on_exit_alert(ExitAlert("s1", T0 + 2, "target_bid", "x"), T0 + 2)
    pt.on_exit_alert(ExitAlert("s1", T0 + 2, "take_profit", "x"), T0 + 2)
    pt.on_exit_alert(ExitAlert("s1", T0 + 2, "btc_target", "x"), T0 + 2)
    pt.on_exit_alert(ExitAlert("s1", T0 + 2, "edge_lost", "x"), T0 + 2)
    pt.on_tick(T0 + 3, book(bid=0.07), mk())
    assert all(t.status == "open" for t in pt.all_trades())
    assert [s.id for s in pt.shadow_signals()] == ["s1"]  # engine keeps defensive checks running
    pt.on_exit_alert(ExitAlert("s1", T0 + 4, "invalidation", "x"), T0 + 4)
    pt.on_tick(T0 + 5, book(bid=0.07), mk())
    assert all(t.status == "closed" and t.exit_reason == "invalidation" for t in pt.all_trades())
    assert all(t.exit_price == pytest.approx(0.07) for t in pt.all_trades())
    assert pt.shadow_signals() == []


def test_defensive_exit_after_trim_sells_remainder():
    pt = open_all()
    pt.on_tick(T0 + 2, book(bid=level(0.40, 5)), mk())
    pt.on_exit_alert(ExitAlert("s1", T0 + 3, "max_hold", "x"), T0 + 3)
    pt.on_tick(T0 + 4, book(bid=0.08), mk())
    t = by(pt)["trim40_run80"]
    assert t.status == "closed" and t.exit_reason == "max_hold" and [e["qty"] for e in t.exits] == [5, 5]


def test_partial_exit_retries_next_tick():
    pt = open_all()
    t40 = level(0.40, 10)
    pt.on_tick(T0 + 2, book(bid=t40, bid_size=4), mk())
    t = by(pt)["full40"]
    assert t.status == "open" and t.exits[0]["qty"] == 4
    pt.on_tick(T0 + 3, book(bid=t40, bid_size=50), mk())
    t = by(pt)["full40"]
    assert t.status == "closed" and sum(e["qty"] for e in t.exits) == 10


def test_pending_defensive_alert_cancels_all_entries():
    pt = PaperTrader(S)
    pt.on_signal(sig(), T0)
    pt.on_exit_alert(ExitAlert("s1", T0, "invalidation", "x"), T0)
    assert all(t.status == "not_filled" for t in pt.all_trades())


def _closed(policy, pnl, sid, peak=0.5, status="closed"):
    return PaperTrade(id=f"{policy}{sid}", signal_id=sid, ticker="KX", direction="UP", setup_type="combined", opportunity_score=80.0,
                      qty=10, status=status, pnl=pnl, exit_ts=float(len(sid)), hold_s=30.0, policy=policy, peak_gain_pct=peak,
                      entry_price=0.06)


def test_metrics_by_policy_and_signals_counted_once():
    trades = [_closed("full40", 1.0, "a", 0.9), _closed("full40", -0.5, "b", 0.1), _closed("full80", 2.0, "a", 0.9),
              _closed("full80", -0.5, "b", 0.1), _closed("legacy_old", 0.3, "c")]
    trades[-1].policy = "default"
    m = full_metrics(trades, signals_total=2, primary="full40")
    assert m["total_signals"] == 2 and m["by_policy"]["full80"]["total_signals"] == 2
    assert m["primary_policy"] == "full40"
    assert m["executable_trades"] == 3 and m["net_pnl"] == pytest.approx(0.8)  # primary + legacy "default" rows
    assert m["by_policy"]["full80"]["net_pnl"] == pytest.approx(1.5)
    rows = {r["policy"]: r for r in compare_policies(trades, ["full40", "full80"])}
    assert rows["full40"]["trades"] == 2 and rows["full40"]["wins"] == 1 and rows["full40"]["win_rate"] == pytest.approx(0.5)
    assert rows["full40"]["avg_peak_gain_pct"] == pytest.approx(0.5)
    assert rows["full40"]["peak_ge_80"] == pytest.approx(0.5) and rows["full40"]["peak_ge_100"] == 0.0
    assert [r["policy"] for r in compare_policies(trades, ["full40", "full80"])][:2] == ["full40", "full80"]


def test_sqlite_migration_from_old_schema():
    tmp = make_tmpdir()
    path = f"{tmp}/old.sqlite"
    con = sqlite3.connect(path)
    con.executescript(
        "CREATE TABLE paper_trades (id TEXT PRIMARY KEY, signal_id TEXT, ticker TEXT, status TEXT, entry_ts REAL, ts REAL, data TEXT NOT NULL);"
        "CREATE TABLE signals (id TEXT PRIMARY KEY, ts REAL NOT NULL, ticker TEXT NOT NULL, status TEXT, data TEXT NOT NULL);"
    )
    old = ('{"id":"old1","signal_id":"s0","ticker":"KX","direction":"UP","setup_type":"combined","opportunity_score":80,'
           '"qty":10,"status":"closed","entry_price":0.2,"exit_price":0.3,"pnl":0.5,"hold_s":10}')
    con.execute("INSERT INTO paper_trades VALUES ('old1','s0','KX','closed',1.0,2.0,?)", (old,))
    con.commit()
    con.close()
    st = SqliteStore(path)
    st2 = SqliteStore(path)  # idempotent re-open
    try:
        cols = {r[1] for r in st._conn.execute("PRAGMA table_info(paper_trades)")}
        assert "policy" in cols
        rows = st2.list_paper_trades()
        assert len(rows) == 1 and rows[0].id == "old1" and rows[0].policy == "default" and rows[0].pnl == 0.5
        new = _closed("full40", 1.0, "zz")
        st.save_paper_trade(new)
        assert [t.id for t in st.list_paper_trades(policy="full40")] == [new.id]
        assert len(st.list_paper_trades()) == 2 and len(st.list_paper_trades(policy="default")) == 1
        st.save_paper_trade(new)  # upsert
        assert len(st.list_paper_trades()) == 2
    finally:
        st.close()
        st2.close()
        rm(tmp)


def test_config_warning_net_upside_pct_above_take_profit():
    assert Settings().config_warnings() == []
    bad = Settings().merged({"scanner": {"min_net_upside_pct": 0.5}})
    assert any("min_net_upside_pct" in w for w in bad.config_warnings())
