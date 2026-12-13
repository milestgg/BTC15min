import base64
import json

import httpx
import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from backend.core.config import Settings
from backend.core.models import KalshiBook
from backend.ingestion.hub import MarketDataHub
from backend.ingestion.kalshi_auth import sign_ws_headers
from backend.ingestion.kalshi_rest import KalshiRestClient, parse_market, parse_orderbook, parse_trade
from backend.ingestion.kalshi_ws import KalshiWsFeed
from backend.ingestion.market_discovery import MarketDiscovery, select_market
from backend.ingestion.timeutil import parse_rfc3339

RAW_MARKET = {
    "ticker": "KXBTC15M-26DEC120430-30", "event_ticker": "KXBTC15M-26DEC120430", "title": "BTC price up in next 15 mins?",
    "yes_sub_title": "Target Price: $47,712.59", "open_time": "2026-12-12T09:15:00Z", "close_time": "2026-12-12T09:30:00Z",
    "expected_expiration_time": "2026-12-12T09:30:30Z", "status": "active", "strike_type": "greater_or_equal",
    "floor_strike": 47712.59, "rules_primary": "rp", "rules_secondary": "rs",
    "price_ranges": [{"start": "0.0000", "end": "0.1000", "step": "0.001"}],
}
OPEN = parse_rfc3339("2026-12-12T09:15:00Z")
CLOSE = parse_rfc3339("2026-12-12T09:30:00Z")


def test_parse_market():
    m = parse_market(RAW_MARKET, {"fee_type": "quadratic", "fee_multiplier": 1})
    assert m.ticker == "KXBTC15M-26DEC120430-30" and m.series_ticker == "KXBTC15M"
    assert m.open_ts == OPEN and m.close_ts == CLOSE and m.close_ts - m.open_ts == 900
    assert m.strike == 47712.59 and m.strike_type == "greater_or_equal" and not m.is_mock
    assert m.expected_expiration_ts == CLOSE + 30 and m.fee_multiplier == 1.0


def test_parse_orderbook_real_shape_and_best_ask():
    resp = {"orderbook_fp": {"yes_dollars": [["0.0010", "4415125.41"], ["0.0700", "4672.99"]],
                             "no_dollars": [["0.0100", "10.00"], ["0.9200", "55.00"]]}}
    yes, no = parse_orderbook(resp)
    assert yes == [(0.07, 4672.99), (0.001, 4415125.41)]  # ascending input -> desc
    assert no[0] == (0.92, 55.0)
    book = KalshiBook("T", 0.0, yes, no)
    assert book.best_bid("UP") == 0.07
    assert book.best_ask("UP") == pytest.approx(1 - 0.92)  # best YES ask = 1 - highest NO bid
    assert book.best_ask("DOWN") == pytest.approx(1 - 0.07)


def test_parse_orderbook_missing_side():
    yes, no = parse_orderbook({"orderbook_fp": {"yes_dollars": [["0.5", "1"]]}})
    assert yes == [(0.5, 1.0)] and no == []


def test_parse_trade():
    t = parse_trade({"trade_id": "x", "ticker": "T", "count_fp": "12.00", "yes_price_dollars": "0.4200", "no_price_dollars": "0.5800",
                     "taker_outcome_side": "no", "created_time": "2026-12-12T09:16:00.5Z"})
    assert t.yes_price == 0.42 and t.count == 12 and t.taker_outcome_side == "no" and t.ts == OPEN + 60.5


# ---------------------------------------------------------------- market selection / transitions
def test_select_market_window():
    cur = parse_market(RAW_MARKET)
    nxt = parse_market({**RAW_MARKET, "ticker": "KXBTC15M-26DEC120445-45", "open_time": "2026-12-12T09:30:00Z", "close_time": "2026-12-12T09:45:00Z"})
    assert select_market([nxt, cur], OPEN + 5) is cur
    assert select_market([nxt, cur], CLOSE - 0.001) is cur
    assert select_market([nxt, cur], CLOSE) is nxt  # open_ts <= now < close_ts
    assert select_market([nxt, cur], OPEN - 1) is None
    inactive = parse_market({**RAW_MARKET, "status": "finalized"})
    assert select_market([inactive], OPEN + 5) is None


class FakeClient:
    def __init__(self, markets):
        self.markets = markets

    async def get_markets(self, *a, **k):
        return self.markets

    async def get_series(self, *a, **k):
        return {"fee_type": "quadratic", "fee_multiplier": 1}


async def test_discovery_transition_and_strike_retry():
    hub = MarketDataHub(Settings())
    cur = parse_market(RAW_MARKET)
    nxt_nostrike = parse_market({**RAW_MARKET, "ticker": "KXBTC15M-26DEC120445-45", "open_time": "2026-12-12T09:30:00Z",
                                 "close_time": "2026-12-12T09:45:00Z", "floor_strike": None})
    events = []
    hub.add_market_listener(lambda old, new: events.append((old.ticker if old else None, new.ticker)))
    client = FakeClient([cur, nxt_nostrike])
    d = MarketDiscovery(hub, client)
    assert (await d.poll_once(OPEN + 10)).ticker == cur.ticker
    assert hub.market.ticker == cur.ticker and events == [(None, cur.ticker)]
    assert d.next_delay(OPEN + 10) > 1.0 and d.next_delay(CLOSE - 1) == 1.0
    # boundary: next market has no strike yet -> not published, old cleared, poll every 1-2 s
    assert await d.poll_once(CLOSE + 0.5) is None
    assert hub.market is None and d.next_delay(CLOSE + 0.5) == 1.0
    ok, reasons = hub.data_ok(CLOSE + 0.5)
    assert not ok and any("market" in r for r in reasons)
    # strike appears
    nxt = parse_market({**RAW_MARKET, "ticker": "KXBTC15M-26DEC120445-45", "open_time": "2026-12-12T09:30:00Z",
                        "close_time": "2026-12-12T09:45:00Z", "floor_strike": 47800.0})
    client.markets = [cur, nxt]
    assert (await d.poll_once(CLOSE + 2.5)).ticker == nxt.ticker
    assert events == [(None, cur.ticker), (cur.ticker, nxt.ticker)] and hub.market.strike == 47800.0


async def test_rest_client_retries_and_parses():
    calls = {"n": 0, "first": True}

    def handler(req: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if req.url.path.endswith("/markets") and calls["first"]:
            calls["first"] = False
            return httpx.Response(429, headers={"Retry-After": "0"})
        if req.url.path.endswith("/series/KXBTC15M"):
            return httpx.Response(200, json={"series": {"ticker": "KXBTC15M", "fee_type": "quadratic", "fee_multiplier": 1}})
        if req.url.path.endswith("/markets"):
            assert req.url.params["series_ticker"] == "KXBTC15M" and req.url.params["status"] == "open"
            return httpx.Response(200, json={"markets": [RAW_MARKET], "cursor": ""})
        if req.url.path.endswith("/orderbook"):
            return httpx.Response(200, json={"orderbook_fp": {"yes_dollars": [["0.4", "1"]], "no_dollars": [["0.5", "2"]]}})
        return httpx.Response(404)

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="https://x/trade-api/v2")
    c = KalshiRestClient(Settings().kalshi, client=http)
    c_sleep_patch = c
    await c.get_series()
    ms = await c_sleep_patch.get_markets()
    assert calls["n"] >= 3 and ms[0].ticker == RAW_MARKET["ticker"]
    yes, no = await c.get_orderbook("T")
    assert yes == [(0.4, 1.0)] and no == [(0.5, 2.0)]
    await c.aclose()


# ---------------------------------------------------------------- signing
def test_sign_ws_headers_verifiable():
    import tempfile
    from pathlib import Path

    with tempfile.TemporaryDirectory() as d:
        _check_sign(Path(d))


def _check_sign(tmp_path):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = tmp_path / "k.pem"
    pem.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    h = sign_ws_headers("kid", str(pem), "GET", "/trade-api/ws/v2", ts_ms=1765531200000)
    assert h["KALSHI-ACCESS-KEY"] == "kid" and h["KALSHI-ACCESS-TIMESTAMP"] == "1765531200000"
    sig = base64.b64decode(h["KALSHI-ACCESS-SIGNATURE"])
    key.public_key().verify(sig, b"1765531200000GET/trade-api/ws/v2",
                            padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH), hashes.SHA256())
    with pytest.raises(Exception):
        key.public_key().verify(sig, b"1765531200000GET/other",
                                padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH), hashes.SHA256())


# ---------------------------------------------------------------- WS snapshot / delta / gap
def ws_feed():
    hub = MarketDataHub(Settings())
    hub.set_market(parse_market(RAW_MARKET), 1000.0)
    f = KalshiWsFeed(hub)
    f.set_ticker(RAW_MARKET["ticker"])
    return hub, f


def test_ws_subscribe_commands():
    _, f = ws_feed()
    c = f.subscribe_commands("T")
    assert c[0]["params"] == {"channels": ["orderbook_delta"], "market_ticker": "T", "use_yes_price": False}
    assert c[1]["params"]["channels"] == ["trade"] and c[1]["params"]["market_tickers"] == ["T"]


def test_ws_snapshot_delta_gap():
    hub, f = ws_feed()
    tk = RAW_MARKET["ticker"]
    assert f.handle_message({"type": "subscribed", "id": 1, "msg": {"channel": "orderbook_delta", "sid": 7}}, 1000.0) is None
    f.handle_message({"type": "orderbook_snapshot", "sid": 7, "seq": 1,
                      "msg": {"market_ticker": tk, "yes_dollars_fp": [["0.40", "10.00"], ["0.45", "5.00"]], "no_dollars_fp": [["0.50", "7.00"]]}}, 1001.0)
    b = hub.kalshi_book
    assert b.yes_bids == [(0.45, 5.0), (0.4, 10.0)] and b.no_bids == [(0.5, 7.0)] and b.valid
    f.handle_message({"type": "orderbook_delta", "sid": 7, "seq": 2,
                      "msg": {"market_ticker": tk, "price_dollars": "0.45", "delta_fp": "-5.00", "side": "yes", "ts_ms": 1001500}}, 1001.5)
    assert hub.kalshi_book.yes_bids == [(0.4, 10.0)]
    f.handle_message({"type": "orderbook_delta", "sid": 7, "seq": 3,
                      "msg": {"market_ticker": tk, "price_dollars": "0.55", "delta_fp": "3.00", "side": "no"}}, 1002.0)
    assert hub.kalshi_book.no_bids[0] == (0.55, 3.0)
    # gap: seq 5 after 3
    cmd = f.handle_message({"type": "orderbook_delta", "sid": 7, "seq": 5,
                            "msg": {"market_ticker": tk, "price_dollars": "0.6", "delta_fp": "1", "side": "no"}}, 1003.0)
    assert cmd["cmd"] == "update_subscription" and cmd["params"] == {"sids": [7], "action": "get_snapshot"}
    assert hub.health["kalshi_book"].gaps == 1 and not hub.kalshi_book.valid
    f.handle_message({"type": "orderbook_snapshot", "sid": 7, "seq": 6,
                      "msg": {"market_ticker": tk, "yes_dollars_fp": [["0.41", "1.00"]]}}, 1004.0)
    assert hub.kalshi_book.valid and hub.kalshi_book.no_bids == []


def test_ws_trade_and_wrong_ticker_ignored():
    hub, f = ws_feed()
    tk = RAW_MARKET["ticker"]
    body = {"trade_id": "t1", "market_ticker": tk, "yes_price_dollars": "0.44", "no_price_dollars": "0.56", "count_fp": "3.00",
            "taker_outcome_side": "yes", "ts_ms": 1765531500000}
    f.handle_message({"type": "trade", "sid": 2, "seq": 1, "msg": body}, 1.0)
    f.handle_message({"type": "trade", "sid": 2, "seq": 2, "msg": body}, 1.0)  # dup
    f.handle_message({"type": "trade", "sid": 2, "seq": 3, "msg": {**body, "trade_id": "t2", "market_ticker": "OTHER"}}, 1.0)
    assert len(hub.kalshi_trades) == 1 and hub.kalshi_trades[0].yes_price == 0.44 and hub.kalshi_trades[0].count == 3
