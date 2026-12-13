"""MarketDataHub: the single object the engine reads from."""

from __future__ import annotations

import asyncio
import collections
import logging
import math
from dataclasses import asdict
from typing import Any, Callable, Literal, Optional

from backend.core.clock import Clock, WallClock
from backend.core.config import Secrets, Settings
from backend.core.models import (
    BookSnapshot,
    FeedHealth,
    KalshiBook,
    KalshiMarket,
    KalshiTrade,
    Trade,
)
from backend.ingestion.candles import CandleAggregator
from backend.ingestion.health import ClockOffsetTracker, new_health_map, refresh_stale, touch

log = logging.getLogger(__name__)

MarketListener = Callable[[Optional[KalshiMarket], KalshiMarket], None]
EventListener = Callable[[str, dict], None]

OFFICIAL_PRICE_UNAVAILABLE = "Official BRTI price unavailable"
BRTI_HISTORY = 4000
BRTI_EVENT_MAX_POINTS = 200  # a full-hour backfill is recorded once, truncated to the newest points
BTC_BOOK_EVENT_DEPTH = 25
BTC_BOOK_EVENT_PERIOD_S = 1.0
KALSHI_BOOK_EVENT_PERIOD_S = 0.25


class MarketDataHub:
    def __init__(self, settings: Settings, secrets: Optional[Secrets] = None, clock: Optional[Clock] = None) -> None:
        self.settings = settings
        self.secrets = secrets or Secrets()
        self.clock: Clock = clock or WallClock()
        self.mode: Literal["mock", "live"] = settings.app.data_mode
        self.candles = CandleAggregator(
            settings.candles.intervals, settings.candles.max_history, settings.candles.fill_gaps
        )
        self.recent_trades: collections.deque[Trade] = collections.deque()
        self.btc_book: Optional[BookSnapshot] = None
        self.last_price: Optional[float] = None
        self.last_trade_ts: Optional[float] = None
        self.ticker_bid: Optional[float] = None  # Coinbase ticker channel best bid/ask
        self.ticker_ask: Optional[float] = None
        self.market: Optional[KalshiMarket] = None
        self.kalshi_book: Optional[KalshiBook] = None
        self.kalshi_trades: collections.deque[KalshiTrade] = collections.deque(maxlen=500)
        self.health: dict[str, FeedHealth] = new_health_map("MOCK DATA" if self.mode == "mock" else "")
        self.offsets = ClockOffsetTracker()
        self._market_listeners: list[MarketListener] = []
        self._event_listeners: list[EventListener] = []
        self._last_notified_market: Optional[KalshiMarket] = None
        self._last_btc_book_event = 0.0
        self._last_kbook_event = 0.0
        self._pending_kbook: Optional[KalshiBook] = None
        self._tasks: list[asyncio.Task] = []
        self._closers: list[Callable[[], Any]] = []
        self.mock_btc: Any = None  # set in mock mode (MockBtcFeed)
        # --- official BRTI (CF Benchmarks index Kalshi settles on)
        # brti_avg60: official ROLLING 60 s BRTI average ending at second ts (Kalshi live_data); brti_spot: official
        # raw per-second BRTI prints (Kalshi WS cfbenchmarks_value, needs credentials).
        self.brti_avg60: collections.deque[tuple[int, float]] = collections.deque(maxlen=BRTI_HISTORY)
        self.brti_spot: collections.deque[tuple[float, float]] = collections.deque(maxlen=BRTI_HISTORY)
        self.avg60_by_sec: dict[int, float] = {}
        self.spot_by_sec: dict[int, float] = {}  # integer second -> last official raw print in that second
        self.brti_avg60_recv: Optional[float] = None  # local receive time of the newest avg60 point
        self.brti_spot_recv: Optional[float] = None
        self.brti_ever = False
        self.brti_ws_window: Optional[dict] = None  # last_60s_windowed_average_15min from the WS (diagnostic)
        # Candles built ONLY from official raw per-second BRTI prints (1 print/s -> 1s/5s/15s/1m/5m/15m OHLC). No gap filling:
        # a period without official prints stays a gap (nothing is invented from Coinbase or from the avg60).
        self.brti_candles = CandleAggregator(settings.candles.intervals, settings.candles.max_history, fill_gaps=False)
        self.brti_history_from: Optional[float] = None  # first second covered by backfilled official history (diagnostic)
        self.brti_history_to: Optional[float] = None
        self.brti_history_prints = 0
        self.settlements: dict[str, dict] = {}  # ticker -> {"expiration_value", "result"} from the REST settlement check
        self.brti_mock: Any = None
        self.feeds: list[Any] = []

    # ------------------------------------------------------------------ listeners
    def add_market_listener(self, cb: MarketListener) -> None:
        self._market_listeners.append(cb)

    def add_event_listener(self, cb: EventListener) -> None:
        self._event_listeners.append(cb)

    def _emit(self, kind: str, payload: dict) -> None:
        for cb in self._event_listeners:
            try:
                cb(kind, payload)
            except Exception:  # noqa: BLE001 - a bad listener must never break ingestion
                log.exception("event listener failed for %s", kind)

    # ------------------------------------------------------------------ BTC inputs
    def on_btc_trade(self, t: Trade, recv_ts: Optional[float] = None, exchange_ts: Optional[float] = None) -> None:
        recv = self.clock.now() if recv_ts is None else recv_ts
        self.candles.on_trade(t)
        self.last_price = t.price
        self.last_trade_ts = t.ts
        self.recent_trades.append(t)
        horizon = t.ts - self.settings.coinbase.recent_trades_window_s
        while self.recent_trades and self.recent_trades[0].ts < horizon:
            self.recent_trades.popleft()
        touch(self.health["coinbase_trades"], recv, exchange_ts if exchange_ts is not None else t.ts, self.offsets)
        self._emit(
            "btc_trade",
            {"ts": t.ts, "price": t.price, "size": t.size, "side": t.side, "trade_id": t.trade_id},
        )

    def on_btc_book(self, snap: BookSnapshot, recv_ts: Optional[float] = None, exchange_ts: Optional[float] = None) -> None:
        recv = self.clock.now() if recv_ts is None else recv_ts
        self.btc_book = snap
        touch(self.health["coinbase_l2"], recv, exchange_ts, self.offsets)
        if recv - self._last_btc_book_event >= BTC_BOOK_EVENT_PERIOD_S:
            self._last_btc_book_event = recv
            self._emit(
                "btc_book",
                {
                    "ts": snap.ts,
                    "bids": [list(x) for x in snap.bids[:BTC_BOOK_EVENT_DEPTH]],
                    "asks": [list(x) for x in snap.asks[:BTC_BOOK_EVENT_DEPTH]],
                    "sequence": snap.sequence,
                    "valid": snap.valid,
                },
            )

    def on_btc_ticker(self, bid: Optional[float], ask: Optional[float]) -> None:
        self.ticker_bid, self.ticker_ask = bid, ask

    # ------------------------------------------------------------------ Kalshi inputs
    def set_market(self, market: KalshiMarket, recv_ts: Optional[float] = None) -> None:
        """Publish a (new or refreshed) market. Listeners are notified when the ticker changes."""
        recv = self.clock.now() if recv_ts is None else recv_ts
        changed = self.market is None or self.market.ticker != market.ticker
        strike_changed = (not changed) and self.market is not None and self.market.strike != market.strike
        prev_notified = self._last_notified_market
        self.market = market
        self.health["kalshi_market"].connected = True  # REST discovery succeeded
        touch(self.health["kalshi_market"], recv)
        if changed:
            self.kalshi_book = None
            self._pending_kbook = None
            self.kalshi_trades.clear()
            self._last_notified_market = market
            log.info(
                "market %s open=%s close=%s strike=%s%s", market.ticker, market.open_ts, market.close_ts,
                market.strike, " (MOCK)" if market.is_mock else "",
            )
            for cb in self._market_listeners:
                try:
                    cb(prev_notified, market)
                except Exception:  # noqa: BLE001
                    log.exception("market listener failed")
        if changed or strike_changed:
            self._emit("kalshi_market", {"ts": recv, **asdict(market)})

    def clear_market(self) -> None:
        """Market expired and no replacement yet (listeners are not called)."""
        self.market = None
        self.kalshi_book = None
        self._pending_kbook = None

    def touch_market(self, recv_ts: Optional[float] = None) -> None:
        self.health["kalshi_market"].connected = True
        touch(self.health["kalshi_market"], self.clock.now() if recv_ts is None else recv_ts)

    def on_kalshi_book(self, book: KalshiBook, recv_ts: Optional[float] = None, exchange_ts: Optional[float] = None) -> None:
        recv = self.clock.now() if recv_ts is None else recv_ts
        if self.market is not None and book.ticker and book.ticker != self.market.ticker:
            return  # late message for a previous market
        self.kalshi_book = book
        touch(self.health["kalshi_book"], recv, exchange_ts, self.offsets)
        if recv - self._last_kbook_event >= KALSHI_BOOK_EVENT_PERIOD_S:
            self._emit_kbook(book, recv)
        else:
            self._pending_kbook = book

    def _emit_kbook(self, book: KalshiBook, recv: float) -> None:
        self._last_kbook_event = recv
        self._pending_kbook = None
        self._emit(
            "kalshi_book",
            {
                "ts": book.ts,
                "ticker": book.ticker,
                "yes_bids": [list(x) for x in book.yes_bids],
                "no_bids": [list(x) for x in book.no_bids],
                "seq": book.seq,
                "valid": book.valid,
            },
        )

    def on_kalshi_trade(self, t: KalshiTrade, recv_ts: Optional[float] = None) -> None:
        if self.market is not None and t.ticker != self.market.ticker:
            return
        self.kalshi_trades.append(t)
        self._emit("kalshi_trade", asdict(t))

    # ------------------------------------------------------------------ official BRTI inputs
    def on_brti_avg60(self, points: list[tuple[int, float]], recv_ts: Optional[float] = None, detail: str = "") -> int:
        """Official rolling-60 s BRTI average points [(second, value)] (any order; duplicates ignored).
        The first call after (re)start / a market change carries the last hour (backfill). Returns #new points."""
        recv = self.clock.now() if recv_ts is None else recv_ts
        new: list[tuple[int, float]] = []
        for t, v in sorted(points):
            t = int(t)
            if v is None or not math.isfinite(v) or v <= 0 or t in self.avg60_by_sec:
                continue
            self.avg60_by_sec[t] = float(v)
            new.append((t, float(v)))
        if new:
            if self.brti_avg60 and new[0][0] < self.brti_avg60[-1][0]:  # older points arrived: rebuild order
                self.brti_avg60 = collections.deque(sorted(self.avg60_by_sec.items())[-BRTI_HISTORY:], maxlen=BRTI_HISTORY)
            else:
                self.brti_avg60.extend(new)
            if len(self.avg60_by_sec) > BRTI_HISTORY + 600:
                cut = self.brti_avg60[0][0]
                for k in [k for k in self.avg60_by_sec if k < cut]:
                    del self.avg60_by_sec[k]
            newest = max(t for t, _ in new)
            if self.brti_avg60_recv is None or newest >= self.brti_avg60[-1][0]:
                self.brti_avg60_recv = recv  # cross-check feed only: it must NOT make the official-price feed look alive
            self.brti_ever = True
            self._emit("brti_avg60", {"ts": recv, "points": [[t, v] for t, v in new[-BRTI_EVENT_MAX_POINTS:]]})
        return len(new)

    def on_brti_spot(
        self, ts: float, value: float, recv_ts: Optional[float] = None, detail: str = "", emit: bool = True
    ) -> None:
        """Official raw BRTI print (1 per second) stamped `ts` (unix seconds, may be fractional). Feeds the BRTI candle
        aggregator directly (the only source of the BRTI candles the analysis runs on)."""
        recv = self.clock.now() if recv_ts is None else recv_ts
        if value is None or not math.isfinite(value) or value <= 0:
            return
        sec = int(math.floor(ts))
        if self.brti_spot and ts <= self.brti_spot[-1][0]:
            return  # duplicate / out of order
        self.brti_spot.append((float(ts), float(value)))
        self.spot_by_sec[sec] = float(value)
        if len(self.spot_by_sec) > BRTI_HISTORY + 600:
            cut = int(self.brti_spot[0][0])
            for k in [k for k in self.spot_by_sec if k < cut]:
                del self.spot_by_sec[k]
        self.brti_candles.on_trade(Trade(float(ts), float(value), 0.0, "buy", ""))
        self.brti_spot_recv = recv
        self.brti_ever = True
        h = self.health["brti"]
        touch(h, recv, float(ts), self.offsets)
        h.connected = True
        if detail:
            h.detail = detail
        if emit:
            payload = {"ts": recv, "t": float(ts), "value": float(value)}
            if self.mode == "mock":
                payload["mock"] = True  # synthetic: must never be mistaken for an official print
            self._emit("brti_spot", payload)

    def load_official_history(self, prints: Any) -> int:
        """Backfill official raw prints [(t, value)] (ascending) recorded earlier (read-only data/raw). Fills the BRTI candles,
        `brti_spot` and `spot_by_sec`; never touches freshness / health, so it can not make a dead feed look alive.
        Prints older than the newest print already held are ignored. Returns the number loaded."""
        n = 0
        for t, v in prints:
            t, v = float(t), float(v)
            if not math.isfinite(v) or v <= 0 or (self.brti_spot and t <= self.brti_spot[-1][0]):
                continue
            self.brti_spot.append((t, v))
            self.spot_by_sec[int(math.floor(t))] = v
            self.brti_candles.on_trade(Trade(t, v, 0.0, "buy", ""))
            if self.brti_history_from is None:
                self.brti_history_from = t
            self.brti_history_to = t
            n += 1
        if len(self.spot_by_sec) > BRTI_HISTORY + 600 and self.brti_spot:
            cut = int(self.brti_spot[0][0])
            for k in [k for k in self.spot_by_sec if k < cut]:
                del self.spot_by_sec[k]
        self.brti_history_prints += n
        return n

    def brti_spot_fresh(self, now: float) -> bool:
        """The newest official raw print was RECEIVED at most `kalshi.official_spot_max_age_s` (3 s) ago."""
        return self.brti_spot_recv is not None and (now - self.brti_spot_recv) <= self.settings.kalshi.official_spot_max_age_s

    def brti_avg60_fresh(self, now: float) -> bool:
        return self.brti_avg60_recv is not None and (now - self.brti_avg60_recv) <= self.settings.kalshi.brti_stale_after_s

    def brti_source(self, now: float) -> str:
        """"kalshi_ws_raw" (official raw per-second BRTI, fresh), "kalshi_live_data_avg60" (only the rolling 60 s average is alive:
        cross-check data, NOT usable for decisions), "none"."""
        if self.brti_spot_fresh(now):
            return "kalshi_ws_raw"
        if self.brti_avg60_fresh(now):
            return "kalshi_live_data_avg60"
        return "none"

    def official_spot(self, now: float) -> Optional[tuple[float, float]]:
        """(print time, value) of the newest official raw BRTI print, ONLY while it is fresh; else None. The single source of
        the price every decision runs on."""
        if self.brti_source(now) != "kalshi_ws_raw" or not self.brti_spot:
            return None
        return self.brti_spot[-1]

    def latest_avg60(self) -> Optional[tuple[int, float]]:
        return self.brti_avg60[-1] if self.brti_avg60 else None

    def latest_spot(self) -> Optional[tuple[float, float]]:
        return self.brti_spot[-1] if self.brti_spot else None

    def on_settlement_result(self, ticker: str, expiration_value: Optional[float], result: str) -> None:
        self.settlements[ticker] = {"expiration_value": expiration_value, "result": result}
        self._emit("kalshi_settlement", {"ts": self.clock.now(), "ticker": ticker, "expiration_value": expiration_value, "result": result})

    # ------------------------------------------------------------------ housekeeping
    def tick(self, now: Optional[float] = None) -> None:
        """Refresh stale flags and flush throttled trailing events. Safe to call every engine tick."""
        now = self.clock.now() if now is None else now
        refresh_stale(
            self.health,
            now,
            {
                "coinbase_l2": self.settings.coinbase.stale_after_s,
                "coinbase_trades": max(self.settings.coinbase.stale_after_s, 15.0),
                "kalshi_market": max(self.settings.kalshi.discovery_poll_s * 3, 30.0),
                "kalshi_book": self.settings.kalshi.stale_after_s,
                "brti": self.settings.kalshi.brti_stale_after_s,
            },
        )
        if self._pending_kbook is not None and now - self._last_kbook_event >= KALSHI_BOOK_EVENT_PERIOD_S:
            self._emit_kbook(self._pending_kbook, now)

    def data_ok(self, now: float) -> tuple[bool, list[str]]:
        self.tick(now)
        reasons: list[str] = []
        if not self.brti_spot_fresh(now):
            reasons.append(OFFICIAL_PRICE_UNAVAILABLE)
        if self.last_price is None:
            reasons.append("no BTC price yet")
        h2, h1 = self.health["coinbase_l2"], self.health["coinbase_trades"]
        if self.btc_book is None:
            reasons.append("no BTC order book")
        elif not self.btc_book.valid:
            reasons.append("BTC order book invalid (resyncing)")
        elif h2.stale:
            reasons.append("BTC order book stale")
        if self.last_price is not None and h1.stale:
            reasons.append("BTC trades stale")
        if self.market is None:
            reasons.append("no active Kalshi market")
        else:
            if self.market.strike is None:
                reasons.append("Kalshi strike not yet available")
            if now >= self.market.close_ts:
                reasons.append("Kalshi market closed; awaiting next")
            if self.kalshi_book is None:
                reasons.append("no Kalshi order book")
            elif not self.kalshi_book.valid:
                reasons.append("Kalshi order book invalid (resyncing)")
            elif self.health["kalshi_book"].stale:
                reasons.append("Kalshi order book stale")
        return (not reasons, reasons)

    # ------------------------------------------------------------------ replay
    def apply_raw_event(self, kind: str, payload: dict) -> None:
        """Feed a recorded raw event back through the hub (used by the replay CLI).
        Uses the event timestamp as 'receive time' so health/staleness follow the SimClock."""
        ts = payload.get("ts", self.clock.now())
        if kind == "btc_trade":
            self.on_btc_trade(Trade(ts, payload["price"], payload["size"], payload["side"], payload.get("trade_id", "")), ts)
        elif kind == "btc_book":
            self.on_btc_book(
                BookSnapshot(
                    ts,
                    [tuple(x) for x in payload["bids"]],
                    [tuple(x) for x in payload["asks"]],
                    payload.get("sequence", 0),
                    payload.get("valid", True),
                ),
                ts,
            )
        elif kind == "kalshi_market":
            d = {k: v for k, v in payload.items() if k != "ts"}
            self.set_market(KalshiMarket(**d), ts)
        elif kind == "kalshi_book":
            self.on_kalshi_book(
                KalshiBook(
                    payload["ticker"],
                    ts,
                    [tuple(x) for x in payload["yes_bids"]],
                    [tuple(x) for x in payload["no_bids"]],
                    payload.get("seq", 0),
                    payload.get("valid", True),
                ),
                ts,
            )
        elif kind == "kalshi_trade":
            self.on_kalshi_trade(KalshiTrade(**payload), ts)
        elif kind == "brti_avg60":
            self.on_brti_avg60([(int(t), float(v)) for t, v in payload.get("points", [])], ts)
        elif kind == "brti_spot":
            if not payload.get("mock") or self.mode == "mock":  # synthetic prints are never official in live mode
                self.on_brti_spot(float(payload.get("t", ts)), float(payload["value"]), ts)
        elif kind == "kalshi_settlement":
            self.settlements[payload["ticker"]] = {
                "expiration_value": payload.get("expiration_value"), "result": payload.get("result", ""),
            }

    # ------------------------------------------------------------------ lifecycle
    def _spawn(self, name: str, coro_fn: Callable[[], Any]) -> None:
        async def guarded() -> None:
            while True:
                try:
                    await coro_fn()
                    return
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001 - never crash the app on feed errors
                    log.exception("task %s crashed; restarting in 2s", name)
                    await asyncio.sleep(2.0)

        self._tasks.append(asyncio.create_task(guarded(), name=name))

    async def start(self) -> None:
        if self._tasks:
            return
        self.mode = self.settings.app.data_mode
        detail = "MOCK DATA" if self.mode == "mock" else ""
        for h in self.health.values():
            h.detail = detail
        if self.mode == "mock":
            from backend.ingestion.mock_feeds import MockBtcFeed, MockKalshiFeed

            log.warning("starting in MOCK mode: all market data is SYNTHETIC")
            btc = MockBtcFeed(self)
            kal = MockKalshiFeed(self, btc)
            self.mock_btc = btc
            self.feeds = [btc, kal]
            btc.prefill()
            from backend.ingestion.brti_feed import MockBrtiFeed

            brti = MockBrtiFeed(self, btc)
            self.brti_mock = brti
            self.feeds.append(brti)
        else:
            from backend.ingestion.coinbase_ws import CoinbaseFeed
            from backend.ingestion.kalshi_feed import KalshiFeed
            from backend.ingestion.kalshi_rest import KalshiRestClient
            from backend.ingestion.market_discovery import MarketDiscovery

            log.info("starting in LIVE mode (Coinbase %s, Kalshi %s)", self.settings.coinbase.ws_url, self.settings.kalshi.rest_url)
            client = KalshiRestClient(self.settings.kalshi)
            self._closers.append(client.aclose)
            from backend.ingestion.brti_feed import BrtiRestFeed, SettlementChecker

            self.feeds = [CoinbaseFeed(self), MarketDiscovery(self, client), KalshiFeed(self, client)]
            self.health["brti"].detail = "official BRTI = Kalshi WS cfbenchmarks_value (needs API credentials)"
            if self.settings.kalshi.brti_use_live_data:
                self.feeds.append(BrtiRestFeed(self, client))  # rolling avg60: cross-check only
            if self.settings.kalshi.settlement_check:
                self.feeds.append(SettlementChecker(self, client))
        for f in self.feeds:
            self._spawn(type(f).__name__, f.run)
        self._spawn("hub_maintenance", self._maintenance)

    async def _maintenance(self) -> None:
        while True:
            await asyncio.sleep(0.25)
            self.tick()

    async def stop(self) -> None:
        tasks, self._tasks = self._tasks, []
        for t in tasks:
            t.cancel()
        for t in tasks:
            try:
                await t
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        for c in self._closers:
            try:
                r = c()
                if asyncio.iscoroutine(r):
                    await r
            except Exception:  # noqa: BLE001
                log.exception("closer failed")
        self._closers.clear()
        for f in self.feeds:
            h = getattr(f, "close", None)
            if h:
                try:
                    h()
                except Exception:  # noqa: BLE001
                    pass
