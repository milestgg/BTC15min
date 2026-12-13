import pytest

from backend.core.config import Settings
from backend.core.models import ExitAlert, KalshiBook, KalshiMarket, PaperTrade, Signal
from backend.paper_trading.metrics import compute_metrics
from backend.paper_trading.simulator import PaperTrader

S = Settings().merged({"paper": {"exit_policies": []}})  # legacy single-trade mode
T0 = 1_000_000.0
CLOSE = T0 + 480.0


def mk(close=CLOSE):
    return KalshiMarket(ticker="KX-1", event_ticker="E", series_ticker="S", title="t", open_ts=close - 900, close_ts=close,
                        expected_expiration_ts=None, strike=50000.0, strike_type="greater_or_equal", status="active")


def book(yes=((0.22, 50),), no=((0.76, 30), (0.75, 30))):
    return KalshiBook("KX-1", T0, yes_bids=list(yes), no_bids=list(no))


def sig(sid="s1", ask=0.24, direction="UP", setup="combined", score=85.0):
    return Signal(id=sid, ts=T0, ticker="KX-1", direction=direction, setup_type=setup, btc_price=49960.0, strike=50000.0, tau_s=480.0,
                  entry_ask=ask, fair_value=0.34, undervaluation=0.1, bull_score=80, bear_score=10, reversal_score=80,
                  opportunity_score=score, btc_target=50030.0, btc_invalidation=49925.0, projected_exit_bid=0.5,
                  invalidation_bid=0.1, net_profit_est=0.2, downside_est=0.1, risk_reward=2.0, max_hold_s=120.0)


def trader(**paper):
    st = S.merged({"paper": paper}) if paper else S
    log = []
    return PaperTrader(st, lambda t: log.append((t.status, t.qty))), log


def test_entry_delay_and_fill():
    pt, log = trader()
    pt.on_signal(sig(), T0)
    assert pt.open_trades()[0].status == "pending"
    pt.on_tick(T0 + 0.2, book(), mk())
    assert pt.open_trades()[0].status == "pending"  # before delay
    pt.on_tick(T0 + 0.5, book(), mk())
    t = pt.open_trades()[0]
    assert t.status == "open" and t.entry_price == pytest.approx(0.24) and t.qty == 10
    assert t.entry_fee == pytest.approx(0.13)  # ceil(0.1277)
    assert [x[0] for x in log] == ["pending", "open"]


def test_not_filled_on_slippage_and_no_book():
    pt, _ = trader()
    pt.on_signal(sig(ask=0.24), T0)
    pt.on_tick(T0 + 1, book(no=((0.74, 30),)), mk())  # ask 0.26 > 0.24 + 0.01
    t = pt.all_trades()[0]
    assert t.status == "not_filled" and "max slippage" in t.note
    pt.on_signal(sig("s2"), T0)
    pt.on_tick(T0 + 1, None, mk())
    assert pt.all_trades()[1].status == "pending"
    pt.on_tick(T0 + 20, None, mk())
    assert pt.all_trades()[1].status == "not_filled" and "no valid order book" in pt.all_trades()[1].note


def test_partial_entry_and_disallowed():
    pt, _ = trader()
    pt.on_signal(sig(), T0)
    pt.on_tick(T0 + 1, book(no=((0.76, 4), (0.75, 3))), mk())
    t = pt.all_trades()[0]
    assert t.status == "open" and t.qty == 7 and "partial entry" in t.note
    assert t.entry_price == pytest.approx((4 * 0.24 + 3 * 0.25) / 7)
    pt2, _ = trader(allow_partial=False)
    pt2.on_signal(sig(), T0)
    pt2.on_tick(T0 + 1, book(no=((0.76, 4),)), mk())
    assert pt2.all_trades()[0].status == "not_filled"


def test_exit_partial_retry_and_pnl_mfe_mae():
    pt, _ = trader()
    pt.on_signal(sig(), T0)
    pt.on_tick(T0 + 1, book(), mk())
    pt.on_tick(T0 + 2, book(yes=((0.20, 50),)), mk())  # mae -0.04
    pt.on_tick(T0 + 3, book(yes=((0.40, 50),)), mk())  # mfe +0.16
    pt.on_exit_alert(ExitAlert("s1", T0 + 4, "target_bid", "x"), T0 + 4)
    pt.on_exit_alert(ExitAlert("s1", T0 + 4, "target_bid", "dup"), T0 + 4)  # ignored
    pt.on_tick(T0 + 4.2, book(yes=((0.40, 6),)), mk())  # before delay
    assert pt.all_trades()[0].status == "open"
    pt.on_tick(T0 + 4.5, book(yes=((0.40, 6),)), mk())  # partial: 6 filled
    t = pt.all_trades()[0]
    assert t.status == "open" and "partial exit 6/10" in t.note
    pt.on_tick(T0 + 5.5, book(yes=((0.38, 10),)), mk())
    assert t.status == "closed" and t.exit_reason == "target_bid"
    assert t.exit_price == pytest.approx((6 * 0.40 + 4 * 0.38) / 10)
    assert t.mfe == pytest.approx(0.16) and t.mae == pytest.approx(-0.04)
    fee_exit = 0.07 * 6 * 0.4 * 0.6, 0.07 * 4 * 0.38 * 0.62
    import math
    exp_fee_exit = math.ceil(fee_exit[0] * 100 - 1e-9) / 100 + math.ceil(fee_exit[1] * 100 - 1e-9) / 100
    assert t.exit_fee == pytest.approx(exp_fee_exit)
    assert t.pnl == pytest.approx((t.exit_price - 0.24) * 10 - 0.13 - exp_fee_exit)
    assert t.hold_s == pytest.approx(4.5)  # entry at T0+1 .. exit completes at T0+5.5


def test_exit_before_entry_cancels():
    pt, _ = trader()
    pt.on_signal(sig(), T0)
    pt.on_exit_alert(ExitAlert("s1", T0 + 0.1, "invalidation", "x"), T0 + 0.1)
    assert pt.all_trades()[0].status == "not_filled"


def trader_nobuf(**paper):
    """Legacy trader with the expiry buffer off so trades really reach settlement (buffer > 0 exits them first)."""
    return PaperTrader(S.merged({"exits": {"expiry_buffer_s": 0}, "paper": paper})), []


def test_expiry_settlement_win_loss_and_flag():
    trader = trader_nobuf
    pt, _ = trader()
    pt.on_signal(sig(), T0)
    pt.on_tick(T0 + 1, book(), mk())
    pt.on_tick(CLOSE + 1, None, None, settle_estimate=50012.0)
    t = pt.all_trades()[0]
    assert t.status == "closed" and t.exit_price == 1.0 and t.exit_reason == "expiry_settlement"
    assert "SETTLED" in t.note and t.exit_fee == 0.0
    assert t.pnl == pytest.approx((1.0 - 0.24) * 10 - 0.13)
    pt2, _ = trader()
    pt2.on_signal(sig(), T0)
    pt2.on_tick(T0 + 1, book(), mk())
    pt2.on_tick(CLOSE + 1, None, None, settle_estimate=49990.0)
    assert pt2.all_trades()[0].exit_price == 0.0
    assert pt2.all_trades()[0].pnl == pytest.approx(-0.24 * 10 - 0.13)
    # no estimate: waits, then infers from last bid
    pt3, _ = trader()
    pt3.on_signal(sig(), T0)
    pt3.on_tick(T0 + 1, book(), mk())
    pt3.on_tick(T0 + 2, book(yes=((0.97, 10),)), mk())
    pt3.on_tick(CLOSE + 1, None, None)
    assert pt3.all_trades()[0].status == "open"
    pt3.on_tick(CLOSE + 61, None, None)
    assert pt3.all_trades()[0].status == "closed" and pt3.all_trades()[0].exit_price == 1.0
    assert "inferred" in pt3.all_trades()[0].note


def test_disabled():
    pt, _ = trader(enabled=False)
    pt.on_signal(sig(), T0)
    assert pt.all_trades() == []


# ----------------------------------------------------------------- metrics
def tr(i, pnl, exit_ts, setup="combined", score=85.0, hold=60.0, mfe=0.1, mae=-0.05, status="closed"):
    return PaperTrade(id=str(i), signal_id=str(i), ticker="T", direction="UP", setup_type=setup, opportunity_score=score, qty=10,
                      status=status, entry_ts=exit_ts - hold, entry_price=0.2, exit_ts=exit_ts, exit_price=0.3, pnl=pnl,
                      mfe=mfe, mae=mae, hold_s=hold, entry_fee=0.1, exit_fee=0.1)


def test_metrics():
    trades = [
        tr(1, 2.0, 100, "combined", 77),
        tr(2, -1.0, 200, "reversal_opportunity", 82),
        tr(3, -3.0, 300, "combined", 91, hold=120.0),
        tr(4, 1.0, 400, "combined", 87),
        tr(5, 0.0, 500, "settlement_undervaluation", 60),
        tr(6, 0.0, 0, status="not_filled"),
        tr(7, 0.0, 0, status="open"),
    ]
    m = compute_metrics(list(reversed(trades)), signals_total=9)  # input order must not matter
    assert m["total_signals"] == 9 and m["executable_trades"] == 5 and m["not_filled"] == 1 and m["open_trades"] == 1
    assert m["wins"] == 2 and m["losses"] == 2 and m["win_rate"] == pytest.approx(0.4)
    assert m["net_pnl"] == pytest.approx(-1.0)
    assert m["avg_profit"] == pytest.approx(1.5) and m["avg_loss"] == pytest.approx(-2.0)
    assert m["profit_factor"] == pytest.approx(3.0 / 4.0)
    # cumulative: 2, 1, -2, -1, -1 -> peak 2, trough -2 -> dd 4
    assert m["max_drawdown"] == pytest.approx(4.0)
    assert m["avg_hold_s"] == pytest.approx((60 * 4 + 120) / 5)
    assert m["avg_mfe"] == pytest.approx(0.1) and m["avg_mae"] == pytest.approx(-0.05)
    assert m["by_setup_type"]["combined"]["trades"] == 3 and m["by_setup_type"]["combined"]["net_pnl"] == pytest.approx(0.0)
    b = m["by_score_bucket"]
    assert b["75-80"]["trades"] == 1 and b["80-85"]["trades"] == 1 and b["85-90"]["trades"] == 1 and b["90-100"]["trades"] == 1 and b["<75"]["trades"] == 1


def test_metrics_empty_and_no_losses():
    m = compute_metrics([], 3)
    assert m["executable_trades"] == 0 and m["win_rate"] is None and m["profit_factor"] is None and m["max_drawdown"] == 0.0
    m2 = compute_metrics([tr(1, 1.0, 10), tr(2, 2.0, 20)], 2)
    assert m2["profit_factor"] is None and m2["max_drawdown"] == 0.0 and m2["win_rate"] == 1.0
