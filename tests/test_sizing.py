"""Dollar-based position sizing ($5 per trade): helper, scanner estimates, paper trader, trims, metrics."""
import pytest

from backend.core.config import Settings
from backend.core.models import KalshiBook, PaperTrade
from backend.paper_trading.metrics import compare_policies, compute_metrics, stake_of
from backend.paper_trading.simulator import ExitPolicy, PaperTrader
from backend.pricing.execution import plan_entry, size_for_budget, stop_loss_bid, take_profit_bid, walk_book
from backend.pricing.fees import kalshi_fee, make_fee_fn
from tests.test_paper_policies import CLOSE, T0, book, mk, sig

DOL = Settings().merged({"paper": {"execution_delay_ms": 0, "sizing_mode": "dollars", "dollars_per_trade": 5.0}})
FEE = make_fee_fn(DOL.kalshi, 1.0)


def total_cost(asks, n):
    e = walk_book(asks, n, "buy", "UP", FEE)
    return e.avg_price * e.filled_qty + e.fee


@pytest.mark.parametrize("price,n,cost,fee,tp,sl", [
    (0.06, 78, 4.68, 0.31, 0.096, 0.034),   # 78 x 6c = $4.68 + ceil(0.07*78*.06*.94 = 30.8c) = 31c -> $4.99; N=79 -> $5.06 > $5
    (0.36, 13, 4.68, 0.21, 0.55, 0.19),
    (0.76, 6, 4.56, 0.08, 0.99, 0.40),
    (0.99, 5, 4.95, 0.01, 0.99, 0.51),
])
def test_size_for_budget_worked_examples(price, n, cost, fee, tp, sl):
    asks = [(price, 10_000)]
    r = size_for_budget(asks, 5.0, FEE, 0.01)
    assert r.qty == n
    assert r.cost == pytest.approx(cost) and r.fee == pytest.approx(fee)
    assert r.total <= 5.0 + 1e-9
    assert total_cost(asks, n + 1) > 5.0  # N is the LARGEST that fits
    pc = r.fee / r.qty
    assert take_profit_bid(price, pc, r.qty, 0.40, FEE) == pytest.approx(tp)
    assert stop_loss_bid(price, pc, r.qty, 0.50, FEE) == pytest.approx(sl)


def test_fee_rounding_matters_at_6c():
    # without fees 5/0.06 = 83 contracts; the cent-rounded order fee brings it to 78
    assert size_for_budget([(0.06, 1000)], 5.0, lambda p, q: 0.0, 0.01).qty == 83
    assert 77 <= size_for_budget([(0.06, 1000)], 5.0, FEE, 0.01).qty <= 80


def test_depth_limited_and_slippage_cap():
    asks = [(0.06, 20), (0.07, 30), (0.20, 1000)]  # 0.20 is outside best + 1c
    r = size_for_budget(asks, 5.0, FEE, 0.01)
    assert r.depth == 50 and r.qty <= 50
    assert r.qty == 50 or total_cost(asks[:2], r.qty + 1) > 5.0
    thin = size_for_budget([(0.06, 12)], 5.0, FEE, 0.01)
    assert thin.qty == 12 and not thin.budget_limited
    assert size_for_budget([], 5.0, FEE, 0.01).qty == 0


def test_walks_multiple_levels():
    asks = [(0.50, 3), (0.51, 100)]
    r = size_for_budget(asks, 5.0, FEE, 0.01)
    assert total_cost(asks, r.qty) <= 5.0 < total_cost(asks, r.qty + 1)
    assert r.qty == 9


def test_min_one_contract_guard():
    assert size_for_budget([(0.99, 10)], 0.50, FEE, 0.01).qty == 1


def test_plan_entry_modes():
    asks = [(0.06, 1000)]
    assert plan_entry(asks, "UP", DOL.paper, 10, FEE).qty == 78
    legacy = Settings().paper
    p = plan_entry(asks, "UP", legacy, 10, FEE)
    assert p.qty == 10 and p.budget is None and p.est.filled_qty == 10


def test_paper_dollar_entry_same_n_all_policies_and_stop_uses_n():
    pt = PaperTrader(DOL)
    pt.on_signal(sig(ask=0.06), T0)
    b = KalshiBook("KX-1", T0, yes_bids=[(0.05, 50)], no_bids=[(0.94, 1000)])
    pt.on_tick(T0 + 1, b, mk())
    ts = pt.all_trades()
    assert len(ts) == 4 and {t.qty for t in ts} == {78}
    t = ts[0]
    assert t.entry_price == pytest.approx(0.06) and t.entry_fee == pytest.approx(0.31)
    assert t.stop_loss_bid == pytest.approx(stop_loss_bid(0.06, 0.31 / 78, 78, 0.5, FEE))


def test_paper_contracts_mode_backcompat():
    S = Settings().merged({"paper": {"execution_delay_ms": 0}})
    pt = PaperTrader(S)
    pt.on_signal(sig(ask=0.06), T0)
    pt.on_tick(T0 + 1, book(ask=0.06), mk())
    assert {t.qty for t in pt.all_trades()} == {10}


def test_paper_depth_limited_entry():
    pt = PaperTrader(DOL)
    pt.on_signal(sig(ask=0.06), T0)
    b = KalshiBook("KX-1", T0, yes_bids=[(0.05, 50)], no_bids=[(0.94, 25), (0.80, 1000)])
    pt.on_tick(T0 + 1, b, mk())
    assert {t.qty for t in pt.all_trades()} == {25}  # the 20c level is beyond max_entry_slippage


@pytest.mark.parametrize("n,frac,trim", [(78, 0.5, 39), (13, 0.5, 6), (7, 0.5, 3), (3, 0.4, 1), (2, 0.1, 1), (1, 0.5, 0)])
def test_trim_split(n, frac, trim):
    pt = PaperTrader(DOL)
    t = PaperTrade(id="x", signal_id="s", ticker="KX-1", direction="UP", setup_type="combined", opportunity_score=80, qty=n)
    assert pt._trim_qty(t, ExitPolicy("p", 0.4, frac, 0.8, True)) == trim


def test_n1_trim_policy_exits_fully_at_trim_tp():
    S = DOL.merged({"paper": {"dollars_per_trade": 0.5}, "exits": {"trailing_enabled": False}})
    pt = PaperTrader(S)
    pt.on_signal(sig(ask=0.60), T0)
    b = KalshiBook("KX-1", T0, yes_bids=[(0.55, 50)], no_bids=[(0.40, 1000)])
    pt.on_tick(T0 + 1, b, mk())
    t = next(x for x in pt.all_trades() if x.policy == "trim40_run80")
    assert t.qty == 1 and t.status == "open"
    tp = take_profit_bid(t.entry_price, t.entry_fee, 1, 0.40, FEE)
    pt.on_tick(T0 + 2, KalshiBook("KX-1", T0, yes_bids=[(min(0.98, tp + 0.01), 50)], no_bids=[(0.30, 50)]), mk())
    pt.on_tick(T0 + 3, KalshiBook("KX-1", T0, yes_bids=[(min(0.98, tp + 0.01), 50)], no_bids=[(0.30, 50)]), mk())
    assert t.status == "closed" and len(t.exits) == 1 and t.exits[0]["reason"] == "take_profit"


def test_tp_and_stop_bids_depend_on_n():
    # the cent-rounded order fee is amortised over N, so fee/ct and the TP price change with N
    n78 = take_profit_bid(0.06, kalshi_fee(0.06, 78) / 78, 78, 0.4, FEE)
    n10 = take_profit_bid(0.06, kalshi_fee(0.06, 10) / 10, 10, 0.4, FEE)
    assert n78 == pytest.approx(0.096) and n10 == pytest.approx(0.097)


def test_metrics_avg_stake_and_return_on_stake():
    def tr(i, qty, entry, fee, pnl, pol="p"):
        return PaperTrade(id=str(i), signal_id=str(i), ticker="T", direction="UP", setup_type="combined", opportunity_score=80,
                          qty=qty, status="closed", entry_price=entry, entry_fee=fee, exit_price=0.1, exit_ts=float(i), pnl=pnl, policy=pol)
    trs = [tr(1, 78, 0.06, 0.31, 1.0), tr(2, 13, 0.36, 0.21, -0.5)]
    assert stake_of(trs[0]) == pytest.approx(78 * 0.06 + 0.31)
    m = compute_metrics(trs, 2)
    stakes = 78 * 0.06 + 0.31 + 13 * 0.36 + 0.21
    assert m["avg_stake"] == pytest.approx(stakes / 2)
    assert m["return_on_stake"] == pytest.approx(0.5 / stakes)
    assert m["net_pnl"] == pytest.approx(0.5)
    row = compare_policies(trs)[0]
    assert row["avg_stake"] == pytest.approx(stakes / 2) and row["return_on_stake"] == pytest.approx(0.5 / stakes)
    assert compute_metrics([], 0)["return_on_stake"] is None


def test_scanner_estimates_use_dollar_n(monkeypatch):
    import tests.test_scanner_core as sc
    from tests.test_scanner_core import S_TP, _cheap_ev as cheap
    shallow = cheap(0.06, 0.09, S_TP.merged({"paper": {"sizing_mode": "dollars"}}))
    assert shallow.quantity == 50 and shallow.qualifies is not None  # book only has 50 at 6c: depth-limited
    monkeypatch.setattr(sc, "_cheap_book", lambda ask: KalshiBook("KX-1", sc.T0, yes_bids=[(round(ask - 0.01, 3), 50)], no_bids=[(round(1 - ask, 3), 1000)]))
    legacy = cheap(0.06, 0.09, S_TP)
    assert legacy.quantity == 10 and legacy.budget is None and legacy.take_profit_bid == pytest.approx(0.097)
    dol = S_TP.merged({"paper": {"sizing_mode": "dollars", "dollars_per_trade": 5.0}})
    ev = cheap(0.06, 0.09, dol)
    n = ev.quantity
    assert 77 <= n <= 80 and ev.budget == 5.0
    fee_fn = make_fee_fn(dol.kalshi, 1.0)
    fee_pc = kalshi_fee(0.06, n) / n
    assert ev.take_profit_bid == pytest.approx(take_profit_bid(0.06, fee_pc, n, 0.40, fee_fn))
    assert ev.stop_loss_bid == pytest.approx(stop_loss_bid(0.06, fee_pc, n, 0.50, fee_fn))
    assert ev.stake == pytest.approx(0.06 * n + kalshi_fee(0.06, n)) and ev.stake <= 5.0
