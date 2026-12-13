import tempfile
from pathlib import Path

from backend.core.models import ExitAlert, PaperTrade, Signal
from backend.storage.sqlite_store import SqliteStore


def sig(i, ticker="T1", ts=1000.0):
    return Signal(id=f"s{i}", ts=ts + i, ticker=ticker, direction="UP", setup_type="combined", btc_price=100000.5, strike=99990.25,
                  tau_s=400.0, entry_ask=0.31, fair_value=0.42, undervaluation=0.11, bull_score=80.0, bear_score=10.0,
                  reversal_score=80.0, opportunity_score=82.5, btc_target=100100.0, btc_invalidation=None, projected_exit_bid=0.5,
                  invalidation_bid=0.2, net_profit_est=0.1, downside_est=0.05, risk_reward=2.0, max_hold_s=120.0,
                  explanation=["a", "b"], config_hash="abc")


def test_signal_round_trip_update_and_filters():
    with tempfile.TemporaryDirectory() as d:
        st = SqliteStore(str(Path(d) / "x.sqlite"))
        for i in range(3):
            st.save_signal(sig(i, "T1" if i < 2 else "T2"))
        got = st.list_signals()
        assert [s.id for s in got] == ["s2", "s1", "s0"]  # newest first
        assert got[2] == sig(0)  # exact dataclass round trip incl None fields/lists
        s = sig(1)
        s.status, s.exit_reason, s.exit_ts = "exited", "target_bid", 1500.0
        st.update_signal(s)
        assert st.get_signal("s1").status == "exited" and len(st.list_signals()) == 3
        assert [x.id for x in st.list_signals(ticker="T1")] == ["s1", "s0"]
        assert len(st.list_signals(limit=2)) == 2
        st.close()


def test_exit_alerts_paper_trades_config():
    with tempfile.TemporaryDirectory() as d:
        st = SqliteStore(str(Path(d) / "x.sqlite"))
        st.save_exit_alert(ExitAlert("s0", 10.0, "invalidation", "dropped", 0.2))
        st.save_exit_alert(ExitAlert("s0", 11.0, "max_hold", "time", None))
        al = st.list_exit_alerts()
        assert [a.reason for a in al] == ["max_hold", "invalidation"] and al[1].bid == 0.2 and al[0].bid is None

        t = PaperTrade(id="p1", signal_id="s0", ticker="T1", direction="DOWN", setup_type="reversal_opportunity", opportunity_score=77.0, qty=10)
        st.save_paper_trade(t)
        t.status, t.entry_ts, t.entry_price, t.pnl = "open", 100.0, 0.3, None
        st.save_paper_trade(t)  # upsert
        t2 = PaperTrade(id="p2", signal_id="s1", ticker="T1", direction="UP", setup_type="combined", opportunity_score=90.0, qty=5, status="closed",
                        entry_ts=200.0, exit_ts=260.0, pnl=-1.25, hold_s=60.0, note="n")
        st.save_paper_trade(t2)
        trades = st.list_paper_trades()
        assert [x.id for x in trades] == ["p2", "p1"] and trades[1] == t and trades[0] == t2
        assert len(st.list_paper_trades(limit=1)) == 1

        assert st.get_config_overrides() == {}
        st.set_config_overrides({"reversal": {"enabled": {"fvg": False}}, "x": [1, 2]})
        assert st.get_config_overrides() == {"reversal": {"enabled": {"fvg": False}}, "x": [1, 2]}
        st.set_config_overrides({})
        assert st.get_config_overrides() == {}
        st.log_no_trade(5.0, "T1", {"reasons": ["spread"]})
        assert st.list_no_trade()[0]["reasons"] == ["spread"]
        st.close()


def test_persists_across_reopen():
    with tempfile.TemporaryDirectory() as d:
        p = str(Path(d) / "sub" / "x.sqlite")
        st = SqliteStore(p)
        st.save_signal(sig(0))
        st.close()
        st2 = SqliteStore(p)
        assert st2.list_signals()[0].id == "s0"
        st2.close()
