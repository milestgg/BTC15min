from backend.core.config import Settings
from backend.ingestion.coinbase_rest import parse_candles
from backend.ingestion.coinbase_ws import CoinbaseFeed
from backend.ingestion.hub import MarketDataHub
from backend.ingestion.timeutil import parse_rfc3339


def mkfeed():
    hub = MarketDataHub(Settings())
    return hub, CoinbaseFeed(hub)


def trade_msg(seq, trades):
    return {"channel": "market_trades", "timestamp": "2026-12-12T09:15:01.123456789Z", "sequence_num": seq,
            "events": [{"type": "update", "trades": trades}]}


def test_parse_rfc3339_nanos():
    assert parse_rfc3339("2026-12-12T09:15:00Z") == parse_rfc3339("2026-12-12T09:15:00.000000000Z")
    assert abs(parse_rfc3339("2026-12-12T09:15:00.5Z") - parse_rfc3339("2026-12-12T09:15:00Z") - 0.5) < 1e-6


def test_aggressor_side_is_inverted_maker_side():
    hub, f = mkfeed()
    m = trade_msg(0, [
        {"trade_id": "1", "product_id": "BTC-USD", "price": "100000.5", "size": "0.01", "side": "SELL", "time": "2026-12-12T09:15:01.1Z"},
        {"trade_id": "2", "product_id": "BTC-USD", "price": "100000.0", "size": "0.02", "side": "BUY", "time": "2026-12-12T09:15:01.2Z"},
    ])
    assert f.handle_message("trades", m, recv_ts=parse_rfc3339("2026-12-12T09:15:01.3Z"))
    trades = list(hub.recent_trades)
    assert [t.side for t in trades] == ["buy", "sell"]  # maker SELL => aggressor buy
    assert trades[0].price == 100000.5 and trades[1].size == 0.02
    assert hub.last_price == 100000.0
    h = hub.health["coinbase_trades"]
    assert not h.stale and 99 < h.latency_ms < 301
    # duplicate trade ids are ignored
    f.handle_message("trades", trade_msg(1, [{"trade_id": "1", "price": "1", "size": "1", "side": "BUY", "time": "2026-12-12T09:15:01.1Z"}]))
    assert len(hub.recent_trades) == 2


def l2(seq, typ, ups):
    return {"channel": "l2_data", "timestamp": "2026-12-12T09:15:01.0Z", "sequence_num": seq,
            "events": [{"type": typ, "product_id": "BTC-USD", "updates": [
                {"side": s, "event_time": "2026-12-12T09:15:01.0Z", "price_level": p, "new_quantity": q} for s, p, q in ups]}]}


def test_l2_snapshot_then_update_publishes_book():
    hub, f = mkfeed()
    t0 = parse_rfc3339("2026-12-12T09:15:01.1Z")
    assert f.handle_message("l2", l2(1, "snapshot", [("bid", "100", "1"), ("bid", "99", "2"), ("offer", "101", "1"), ("offer", "102", "3")]), t0)
    assert hub.btc_book.bids[0] == (100.0, 1.0) and hub.btc_book.asks[0] == (101.0, 1.0)
    assert f.handle_message("l2", l2(2, "update", [("bid", "100", "0"), ("offer", "101.5", "4")]), t0 + 0.5)
    b = hub.btc_book
    assert b.bids[0] == (99.0, 2.0) and b.asks[0] == (101.0, 1.0) and b.asks[1] == (101.5, 4.0) and b.valid


def test_l2_sequence_gap_invalidates_and_requests_reconnect():
    hub, f = mkfeed()
    t0 = parse_rfc3339("2026-12-12T09:15:01.1Z")
    assert f.handle_message("l2", l2(5, "snapshot", [("bid", "100", "1"), ("offer", "101", "1")]), t0)
    assert not f.handle_message("l2", l2(7, "update", [("bid", "100", "2")]), t0 + 1)  # gap
    assert hub.health["coinbase_l2"].gaps == 1 and hub.health["coinbase_trades"].gaps == 0
    assert hub.btc_book is not None and not hub.btc_book.valid
    f.reset_connection("l2")  # reconnect resets sequence
    assert f.handle_message("l2", l2(0, "snapshot", [("bid", "100", "1"), ("offer", "101", "1")]), t0 + 2)
    assert hub.btc_book.valid


def test_trade_connection_gap_counted():
    hub, f = mkfeed()
    f.handle_message("trades", {"channel": "heartbeats", "timestamp": "2026-12-12T09:15:01Z", "sequence_num": 0, "events": []})
    assert not f.handle_message("trades", {"channel": "heartbeats", "timestamp": "2026-12-12T09:15:02Z", "sequence_num": 3, "events": []})
    assert hub.health["coinbase_trades"].gaps == 1


def test_crossed_book_requests_resync():
    hub, f = mkfeed()
    t0 = 1_800_000_000.0
    f.handle_message("l2", l2(1, "snapshot", [("bid", "100", "1"), ("offer", "101", "1")]), t0)
    assert not f.handle_message("l2", l2(2, "update", [("bid", "105", "1")]), t0 + 1)
    assert not hub.btc_book.valid


def test_ticker_and_heartbeat():
    hub, f = mkfeed()
    f.handle_message("trades", {"channel": "ticker", "timestamp": "2026-12-12T09:15:01Z", "sequence_num": 1,
                                "events": [{"type": "update", "tickers": [{"product_id": "BTC-USD", "price": "1", "best_bid": "99.5", "best_ask": "100.5"}]}]})
    assert hub.ticker_bid == 99.5 and hub.ticker_ask == 100.5
    f.handle_message("trades", {"channel": "heartbeats", "timestamp": "2026-12-12T09:15:01Z", "sequence_num": 2, "events": [{"heartbeat_counter": 1}]},
                     recv_ts=parse_rfc3339("2026-12-12T09:15:01.05Z"))
    h = hub.health["coinbase_trades"]
    assert h.last_msg_ts is not None and not h.stale and 40 < h.latency_ms < 60


def test_candle_rest_parse_sorted():
    p = {"candles": [
        {"start": "1200", "low": "1", "high": "3", "open": "2", "close": "2.5", "volume": "10"},
        {"start": "1140", "low": "1", "high": "3", "open": "2", "close": "2.5", "volume": "5"},
    ]}
    cs = parse_candles(p, 60)
    assert [c.start for c in cs] == [1140, 1200] and cs[0].volume == 5 and cs[0].closed and cs[0].buy_volume == 0
