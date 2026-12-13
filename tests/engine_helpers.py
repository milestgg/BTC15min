"""Helpers that build an Engine with a fabricated (non-network) hub state under a SimClock."""

from __future__ import annotations

import math
import random
import shutil
import tempfile
from typing import Optional

from backend.api.engine import Engine
from backend.core.clock import SimClock
from backend.core.config import Settings, load_settings
from backend.core.models import BookSnapshot, KalshiBook, KalshiMarket, Trade
from backend.ingestion.hub import MarketDataHub

BASE = 1_800_000_000 // 900 * 900  # a 15-minute boundary
HIST_S = 1500
OFFSET = -23.0  # official BRTI = synthetic Coinbase price + OFFSET (a deliberately large, visible difference)


def make_settings(tmp: str, **over) -> Settings:
    s = load_settings().merged(
        {"app": {"data_mode": "mock", "sqlite_path": f"{tmp}/t.sqlite", "data_dir": tmp, "record_raw_events": False}}
    )
    return s.merged(over) if over else s


def make_tmpdir() -> str:
    return tempfile.mkdtemp(prefix="btcedge_")


def rm(tmp: str) -> None:
    shutil.rmtree(tmp, ignore_errors=True)


def mk_market(open_ts: float, strike: Optional[float], ticker: Optional[str] = None) -> KalshiMarket:
    return KalshiMarket(
        ticker=ticker or f"TEST-{int(open_ts)}", event_ticker="TEST", series_ticker="TEST", title="t",
        open_ts=open_ts, close_ts=open_ts + 900, expected_expiration_ts=open_ts + 960, strike=strike,
        strike_type="greater_or_equal", status="active", price_ranges=[], is_mock=True,
    )


def mk_kbook(ticker: str, ts: float, yes_bid: float = 0.48, yes_ask: float = 0.52, size: float = 200.0) -> KalshiBook:
    yes = [(round(yes_bid - 0.01 * i, 3), size) for i in range(6)]
    no = [(round(1.0 - yes_ask - 0.01 * i, 3), size) for i in range(6)]
    return KalshiBook(ticker, ts, yes, no, 1, True)


def mk_btc_book(ts: float, mid: float) -> BookSnapshot:
    bb = math.floor(mid)
    return BookSnapshot(ts, [(bb - i, 1.0) for i in range(30)], [(bb + 1 + i, 1.0) for i in range(30)], 1, True)


def build_engine(tmp: str, now_off: float = 600.0, strike_delta: float = 0.0, seed: int = 1, **over):
    """Engine + hub holding ~25 min of synthetic trades, a market opened at BASE and fresh books at BASE+now_off."""
    settings = make_settings(tmp, **over)
    clock = SimClock(BASE - HIST_S)
    hub = MarketDataHub(settings, clock=clock)
    eng = Engine(settings, clock=clock, hub=hub, publish=False)
    rng = random.Random(seed)
    px = 100_000.0
    t = BASE - HIST_S
    end = BASE + now_off
    while t < end:
        px += rng.gauss(0, 4.0)
        side = "buy" if rng.random() < 0.5 else "sell"
        hub.on_btc_trade(Trade(t, round(px, 2), 0.05, side, f"s{int(t * 10)}"), recv_ts=t)
        if t == int(t):  # one official raw BRTI print per second = the synthetic Coinbase price + OFFSET
            hub.on_brti_spot(float(t), round(px + OFFSET, 2), recv_ts=t)
        t += 0.5
    clock.set(end)
    hub.on_brti_spot(float(end), round(px + OFFSET, 2), recv_ts=end)
    eng.prime_from_candles()
    hub.on_btc_book(mk_btc_book(end, px), recv_ts=end)
    mkt = mk_market(BASE, round(px + OFFSET + strike_delta, 2))  # strike in official BRTI terms
    hub.set_market(mkt, end)
    hub.on_kalshi_book(mk_kbook(mkt.ticker, end), recv_ts=end)
    return eng, hub, clock, mkt, px


def refresh_feeds(hub: MarketDataHub, now: float, mid: float) -> None:
    """Simulate fresh feed messages at `now` (keeps data_ok True); `mid` is the Coinbase price, the official print is mid + OFFSET."""
    hub.on_brti_spot(float(now), round(mid + OFFSET, 2), recv_ts=now)
    hub.on_btc_trade(Trade(now, mid, 0.01, "buy", f"r{now}"), recv_ts=now)
    hub.on_btc_book(mk_btc_book(now, mid), recv_ts=now)
    if hub.market is not None:
        hub.touch_market(now)
        hub.on_kalshi_book(mk_kbook(hub.market.ticker, now), recv_ts=now)
