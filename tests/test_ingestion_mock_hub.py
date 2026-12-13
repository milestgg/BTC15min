import asyncio
import math
import time

from backend.core.clock import SimClock, WallClock
from backend.core.config import Settings
from backend.ingestion.health import ClockOffsetTracker
from backend.ingestion.hub import MarketDataHub
from backend.ingestion.mock_feeds import MockBtcModel, mock_price_ranges, mock_tick, settlement_prob_up


def test_clocks():
    c = SimClock(100.0)
    c.advance(5)
    assert c.now() == 105.0
    c.set(50)
    assert c.now() == 50.0
    assert abs(WallClock().now() - time.time()) < 1


def test_offset_tracker():
    t = ClockOffsetTracker(alpha=0.5)
    assert t.update("f", 10.1, 10.0) == (10.1 - 10.0) * 1000
    t.update("f", 10.3, 10.0)
    assert 100 < t.offset_ms["f"] < 300


def test_mock_model_trades_sides_and_sweeps():
    m = MockBtcModel(1_800_000_000.0, seed=3)
    trades = []
    for _ in range(int(500 / 0.25)):
        trades += m.step(0.25)
    rate = len(trades) / 500
    assert 5 <= rate <= 25
    assert {t.side for t in trades} == {"buy", "sell"}
    assert m.sweeps_done >= 1  # engineered sweep within ~8 minutes of sim time
    assert 80_000 < m.mid < 120_000
    b = m.book(m.ts)
    assert len(b.bids) == 50 and len(b.asks) == 50 and b.bids[0][0] < b.asks[0][0]
    assert b.bids == sorted(b.bids, key=lambda x: -x[0])


def test_mock_vol_in_range():
    m = MockBtcModel(1_800_000_000.0, seed=5)
    px = []
    for _ in range(2400):
        m.step(0.25)
        px.append(m.mid)
    # 1-second-ish log returns: annualized vol roughly 30-120% (loose; sweeps add jumps)
    rets = [math.log(px[i + 4] / px[i]) for i in range(0, len(px) - 4, 4)]
    sd = (sum(r * r for r in rets) / len(rets)) ** 0.5
    ann = sd * math.sqrt(365.25 * 86400)
    assert 0.2 < ann < 2.0


def test_mock_tick_and_fair_helper():
    assert mock_tick(0.05) == 0.001 and mock_tick(0.5) == 0.01 and mock_tick(0.95) == 0.001
    assert len(mock_price_ranges()) == 3
    p_at = settlement_prob_up(100.0, 100.0, 300, 1.0, [])
    assert abs(p_at - 0.5) < 1e-6
    assert settlement_prob_up(110.0, 100.0, 300, 0.1, []) > 0.99
    assert settlement_prob_up(100.0, 110.0, 30, 1.0, [100.0] * 30) < 0.01  # inside window, already observed


async def test_hub_mock_mode_populates_everything():
    s = Settings()
    s.app.data_mode = "mock"
    hub = MarketDataHub(s)
    events = []
    hub.add_event_listener(lambda k, p: events.append(k))
    changes = []
    hub.add_market_listener(lambda old, new: changes.append(new.ticker))
    await hub.start()
    try:
        deadline = time.time() + 6
        while time.time() < deadline:
            if hub.kalshi_book is not None and hub.btc_book is not None and hub.market is not None and len(hub.recent_trades) > 20:
                break
            await asyncio.sleep(0.1)
        await asyncio.sleep(1.0)
        now = time.time()
        assert hub.mode == "mock"
        assert hub.market is not None and hub.market.is_mock and hub.market.ticker.startswith("MOCK-")
        assert hub.market.close_ts - hub.market.open_ts == 900 and hub.market.strike
        assert hub.btc_book is not None and len(hub.btc_book.bids) >= 20
        assert hub.kalshi_book is not None and hub.kalshi_book.ticker == hub.market.ticker
        assert hub.kalshi_book.yes_bids == sorted(hub.kalshi_book.yes_bids, key=lambda x: -x[0])
        assert hub.kalshi_book.best_bid("UP") is not None and hub.kalshi_book.best_ask("UP") is not None
        assert len(hub.candles.get(60)) > 5 and hub.candles.get(1)
        assert hub.last_price and 80_000 < hub.last_price < 120_000
        assert all(h.detail == "MOCK DATA" for h in hub.health.values())
        ok, reasons = hub.data_ok(now)
        assert ok, reasons
        assert {"btc_trade", "btc_book", "kalshi_market", "kalshi_book"} <= set(events)
        assert len(changes) == 1
    finally:
        await hub.stop()


def test_data_ok_reasons_when_empty_and_stale():
    hub = MarketDataHub(Settings())
    ok, reasons = hub.data_ok(1000.0)
    assert not ok and any("BTC price" in r for r in reasons) and any("market" in r for r in reasons)


def test_replay_apply_raw_event_round_trip():
    src = MarketDataHub(Settings())
    out = []
    src.add_event_listener(lambda k, p: out.append((k, p)))
    from backend.core.models import BookSnapshot, KalshiBook, KalshiTrade, Trade
    from backend.ingestion.market_discovery import select_market  # noqa: F401
    from backend.ingestion.mock_feeds import MockKalshiFeed, MockBtcFeed

    btc = MockBtcFeed(src, seed=1, prefill_s=120)
    btc.prefill()
    k = MockKalshiFeed(src, btc, seed=1)
    now = time.time()
    mk = k._make_market(now)
    src.set_market(mk, now)
    src.on_btc_trade(Trade(now, 100000.0, 0.1, "buy", "a"), now)
    src.on_btc_book(BookSnapshot(now, [(99999.0, 1.0)], [(100000.0, 1.0)], 1), now)
    src.on_kalshi_book(KalshiBook(mk.ticker, now, [(0.4, 10.0)], [(0.55, 5.0)], 1), now)
    src.on_kalshi_trade(KalshiTrade(now, mk.ticker, 0.45, 2.0, "yes", "t"), now)
    dst = MarketDataHub(Settings(), clock=SimClock(now))
    for kind, p in out:
        dst.apply_raw_event(kind, p)
    assert dst.market.ticker == mk.ticker and dst.market.is_mock and dst.market.strike == mk.strike
    assert dst.btc_book.bids == [(99999.0, 1.0)] and dst.kalshi_book.no_bids == [(0.55, 5.0)]
    assert dst.last_price == 100000.0 and len(dst.kalshi_trades) == 1
