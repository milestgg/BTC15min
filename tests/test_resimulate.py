import asyncio
import time

from backend.core.models import PaperTrade, Signal
from backend.paper_trading.resimulate import main as resim_main
from backend.storage.parquet_recorder import iter_raw_events
from backend.storage.sqlite_store import SqliteStore
from tests.engine_helpers import make_settings, make_tmpdir, rm
from tests.test_replay import _record_mock_session

POLICIES = ["full40", "full60", "full80", "trim40_run80"]


def _signal(ticker, ts, ask, side="UP"):
    return Signal(id="sig1", ts=ts, ticker=ticker, direction=side, setup_type="combined", btc_price=50000.0, strike=50000.0,
                  tau_s=500.0, entry_ask=ask, fair_value=ask + 0.1, undervaluation=0.1, bull_score=80, bear_score=10,
                  reversal_score=80, opportunity_score=85.0, btc_target=None, btc_invalidation=None, projected_exit_bid=None,
                  invalidation_bid=None, net_profit_est=0.1, downside_est=0.1, risk_reward=2.0, max_hold_s=120.0)


def _old_trade(sig, pol):
    return PaperTrade(id=f"old-{pol}", signal_id=sig.id, ticker=sig.ticker, direction=sig.direction, setup_type="combined",
                      opportunity_score=85.0, qty=10, status="closed", entry_ts=sig.ts + 0.5, entry_price=0.5, entry_fee=0.18,
                      exit_ts=sig.ts + 5, exit_price=0.4, pnl=-1.18, exit_reason="stop_loss", policy=pol)


def _snapshot(path):
    st = SqliteStore(path)
    try:
        return sorted((t.policy, t.qty, t.entry_price, t.exit_price, t.exit_reason, t.status, t.pnl) for t in st.list_paper_trades()), \
            {s.id: (s.quantity, s.budget, s.take_profit_bid, s.stop_loss_bid) for s in st.list_signals()}
    finally:
        st.close()


def test_resimulate_replaces_trades_dry_run_and_idempotent():
    tmp = make_tmpdir()
    try:
        t0 = time.time() - 1
        asyncio.run(_record_mock_session(tmp, 6.0))
        events = list(iter_raw_events(f"{tmp}/raw", t0, time.time() + 1))
        mk = next(p for _, k, p in events if k == "kalshi_market")
        ticker = mk.get("ticker") or mk.get("market", {}).get("ticker")
        assert ticker
        sig_ts = events[0][0] + 3.0
        sig = _signal(ticker, sig_ts, 0.5)
        db = f"{tmp}/t.sqlite"
        st = SqliteStore(db)
        st.save_signal(sig)
        for p in POLICIES:
            st.save_paper_trade(_old_trade(sig, p))
        st.close()

        argv = ["--db", db, "--data", f"{tmp}/raw", "--warmup-s", "5"]
        before = _snapshot(db)
        assert resim_main(argv + ["--dry-run"]) == 0
        assert _snapshot(db) == before  # dry run is a no-op

        assert resim_main(argv) == 0
        after, sigs = _snapshot(db)
        assert after != before[0]
        assert sorted(p for p, *_ in after) == sorted(POLICIES)  # one trade per signal x policy, old ones gone
        assert sigs["sig1"][1] == 5.0 and sigs["sig1"][0] >= 1  # sizing stored on the signal
        st = SqliteStore(db)
        ids = [t.id for t in st.list_paper_trades()]
        st.close()
        assert len(ids) == 4 and not any(i.startswith('old-') for i in ids)
        assert resim_main(argv) == 0
        again, sigs2 = _snapshot(db)
        assert again == after and sigs2 == sigs  # idempotent
    finally:
        rm(tmp)
