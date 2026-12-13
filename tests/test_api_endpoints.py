import time

import pytest
from fastapi.testclient import TestClient

from backend.api.app import create_app
from tests.engine_helpers import make_tmpdir, rm, make_settings
from tests.test_engine_pipeline import STATE_KEYS


@pytest.fixture(scope="module")
def client():
    tmp = make_tmpdir()
    app = create_app(make_settings(tmp), frontend_dist=None)
    with TestClient(app) as c:
        deadline = time.time() + 15
        while time.time() < deadline:  # wait for the first engine tick with a priced market
            st = c.get("/api/state").json()
            if st.get("fair_value") is not None:
                break
            time.sleep(0.3)
        yield c
    rm(tmp)


def test_health(client):
    h = client.get("/api/health").json()
    assert h["mode"] == "mock" and h["status"] in ("ok", "degraded")
    names = {f["name"] for f in h["feeds"]}
    assert {"coinbase_l2", "coinbase_trades", "kalshi_market", "kalshi_book"} <= names
    assert all("MOCK" in f["detail"] for f in h["feeds"])


def test_state_has_every_key(client):
    st = client.get("/api/state").json()
    assert STATE_KEYS <= set(st)
    assert {"price", "bid", "ask", "mid", "ref_price", "basis", "basis_known", "strike_proxy", "ts"} <= set(st["btc"])
    assert st["market"]["strike"] is not None and st["market"]["tau_s"] > 0
    assert st["fair_value"]["p_up"] is not None
    assert set(st["contracts"]) == {"UP", "DOWN"} and st["contracts"]["UP"] is not None
    assert set(st["projections"]) == {"UP", "DOWN"}
    g = st["scenario_grid"]
    assert g and len(g["up"]) == len(g["prices"]) and len(g["up"][0]) == len(g["horizons"])
    assert set(st["analysis"]) >= {"zones", "liquidity_levels", "sweeps", "fvgs", "structure", "orderflow", "bullish", "bearish",
                                   "nearest_support", "nearest_resistance", "nearest_support_to_strike",
                                   "nearest_resistance_to_strike", "targets_up", "targets_down"}
    assert set(st["no_trade"]) == {"active", "reasons"}
    assert set(st["paper"]) == {"open_trades", "metrics"}
    assert "secret" not in str(st).lower()


def test_candles_shape(client):
    r = client.get("/api/candles", params={"tf": 60, "limit": 50}).json()
    assert r["tf"] == 60 and 0 < len(r["candles"]) <= 50
    c = r["candles"][-1]
    assert {"start", "interval", "open", "high", "low", "close", "volume", "buy_volume", "sell_volume", "trades", "closed"} <= set(c)
    for k in ("vwap", "ema9", "ema21"):
        assert isinstance(r["overlays"][k], list)
    assert set(r["overlays"]["ema9"][0]) == {"time", "value"}  # the mock prefill holds ~20 BRTI minutes (< 21 bars for ema21)
    assert r["source"] == "brti" and "history_shifted_until" not in r["meta"]
    assert client.get("/api/candles", params={"tf": 7}).status_code == 400
    for tf in (1, 5, 15, 300, 900):
        assert client.get("/api/candles", params={"tf": tf, "limit": 10}).status_code == 200


def test_config_get_put(client):
    cfg = client.get("/api/config").json()
    base = cfg["scanner"]["min_reversal_score"]
    assert "kalshi_api_key_id" not in str(cfg)
    r = client.put("/api/config", json={"scanner": {"min_reversal_score": 66.0}})
    assert r.status_code == 200 and r.json()["scanner"]["min_reversal_score"] == 66.0
    assert client.get("/api/config").json()["scanner"]["min_reversal_score"] == 66.0
    client.put("/api/config", json={"scanner": {"min_reversal_score": base}})


def test_config_put_invalid_422(client):
    r = client.put("/api/config", json={"scanner": {"min_reversal_score": "high"}})
    assert r.status_code == 422 and r.json()["detail"][0]["loc"][:2] == ["scanner", "min_reversal_score"]
    r = client.put("/api/config", json={"made_up": {"x": 1}})
    assert r.status_code == 422
    assert client.get("/api/config").json()["scanner"]["min_reversal_score"] != "high"


def test_scenario(client):
    st = client.get("/api/state").json()
    p = st["btc"]["price"]
    a = client.post("/api/scenario", json={"btc_price": p + 150, "horizon_s": 30}).json()
    b = client.post("/api/scenario", json={"btc_price": p - 150, "horizon_s": 30}).json()
    assert {"btc_price", "horizon_s", "tau_after_s", "up_value", "down_value", "up_low", "up_high", "mean", "sd"} <= set(a)
    assert a["up_value"] > b["up_value"]
    assert client.post("/api/scenario", json={"horizon_s": 3}).status_code == 422


def test_lists(client):
    for path in ("/api/signals", "/api/exit_alerts", "/api/paper/trades"):
        r = client.get(path)
        assert r.status_code == 200 and isinstance(r.json(), list)
    m = client.get("/api/paper/metrics").json()
    assert {"total_signals", "executable_trades", "win_rate", "net_pnl", "by_setup_type", "by_score_bucket"} <= set(m)


def test_ws_streams_state_and_candles(client):
    with client.websocket_connect("/ws") as ws:
        first = ws.receive_json()
        assert first["type"] == "state" and STATE_KEYS <= set(first["data"])
        kinds = set()
        deadline = time.time() + 6
        while time.time() < deadline and not {"state", "candle"} <= kinds:
            m = ws.receive_json()
            kinds.add(m["type"])
            if m["type"] == "candle":
                assert isinstance(m["tf"], int) and {"start", "open", "close"} <= set(m["data"])
        assert {"state", "candle"} <= kinds


def test_unknown_api_route_404(client):
    assert client.get("/api/nope").status_code == 404


def test_mock_brti_is_published_and_labeled(client):
    st = client.get("/api/state").json()
    b = st["btc"]
    assert b["brti_mock"] is True and b["brti_source"] in ("kalshi_ws_raw", "kalshi_live_data_avg60")
    assert b["brti_avg60"] is not None and b["brti_avg60_age_s"] < 10
    assert b["price"] == pytest.approx(b["brti_spot"]) and b["coinbase_price"] is not None
    assert b["basis_source"] == "none" and b["basis"] == 0.0 and b["price_source"] == "brti_official"
    brti = {h["name"]: h for h in st["health"]}["brti"]
    assert "MOCK" in brti["detail"] and not brti["stale"]


def test_candles_source_param(client):
    default = client.get("/api/candles", params={"tf": 15, "limit": 50}).json()
    assert default["source"] == "brti"  # the official BRTI is the only default
    cb = client.get("/api/candles", params={"tf": 15, "limit": 50, "source": "coinbase"}).json()
    assert cb["source"] == "coinbase" and cb["candles"][-1]["volume"] >= 0 and "not used for settlement" in cb["meta"]["label"]
    br = client.get("/api/candles", params={"tf": 15, "limit": 50, "source": "brti"}).json()
    assert br["source"] == "brti" and br["candles"] and br["meta"]["price_source"] in ("official_raw", "unavailable")
    assert br["brti_avg60"] and {"time", "value"} <= set(br["brti_avg60"][0])
    assert client.get("/api/candles", params={"tf": 15, "source": "nope"}).status_code == 422


def test_scenario_is_in_brti_terms(client):
    st = client.get("/api/state").json()
    px = st["btc"]["price"]
    r = client.post("/api/scenario", json={"btc_price": px, "horizon_s": 0}).json()
    assert r["btc_price"] == pytest.approx(px) and r["basis"] == pytest.approx(st["btc"]["basis"], abs=2.0)
    hi = client.post("/api/scenario", json={"btc_price": px + 200, "horizon_s": 0}).json()
    lo = client.post("/api/scenario", json={"btc_price": px - 200, "horizon_s": 0}).json()
    assert hi["up_value"] >= r["up_value"] >= lo["up_value"]
