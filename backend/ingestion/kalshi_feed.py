"""Kalshi order book / trades feed: WebSocket if credentials, otherwise REST polling."""

from __future__ import annotations

import asyncio
import collections
import logging
from typing import TYPE_CHECKING, Callable, Optional

from backend.core.models import KalshiBook
from backend.ingestion.kalshi_rest import KalshiRestClient

if TYPE_CHECKING:
    from backend.ingestion.hub import MarketDataHub

log = logging.getLogger(__name__)


class KalshiRestPoller:
    def __init__(self, hub: "MarketDataHub", client: KalshiRestClient, standby: Optional[Callable[[], bool]] = None) -> None:
        self.hub = hub
        self.client = client
        self.cfg = hub.settings.kalshi
        self.standby = standby  # returns True while another source (the WS) is healthy: do not poll
        self._seq = 0
        self._seen: collections.deque[str] = collections.deque(maxlen=2000)
        self._seen_set: set[str] = set()
        self._last_trade_ts: Optional[float] = None
        self._trade_ticker: Optional[str] = None

    async def poll_book(self, ticker: str) -> None:
        yes, no = await self.client.get_orderbook(ticker)
        now = self.hub.clock.now()
        self._seq += 1
        self.hub.on_kalshi_book(KalshiBook(ticker, now, yes, no, self._seq, True), now)

    async def poll_trades(self, ticker: str) -> None:
        now = self.hub.clock.now()
        if self._trade_ticker != ticker:
            self._trade_ticker = ticker
            self._last_trade_ts = now - 60
            self._seen.clear()
            self._seen_set.clear()
        trades = await self.client.get_trades(ticker, min_ts=(self._last_trade_ts or now) - 2)
        for t in trades:
            if t.trade_id and t.trade_id in self._seen_set:
                continue
            if t.trade_id:
                if len(self._seen) == self._seen.maxlen:
                    self._seen_set.discard(self._seen[0])
                self._seen.append(t.trade_id)
                self._seen_set.add(t.trade_id)
            self.hub.on_kalshi_trade(t, now)
            self._last_trade_ts = max(self._last_trade_ts or 0.0, t.ts)

    async def run(self) -> None:
        h = self.hub.health["kalshi_book"]
        h.detail = "rest polling"
        next_trades = 0.0
        loop = asyncio.get_running_loop()
        while True:
            m = self.hub.market
            if m is None or (self.standby is not None and self.standby()):
                await asyncio.sleep(0.5)
                continue
            if self.standby is not None:
                h.detail = "rest polling (ws fallback)"
            t0 = loop.time()
            try:
                await self.poll_book(m.ticker)
                h.connected = True
                if t0 >= next_trades:
                    next_trades = t0 + self.cfg.rest_poll_trades_s
                    await self.poll_trades(m.ticker)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                h.connected = False
                h.reconnects += 1
                log.warning("kalshi rest poll error: %r", e)
                await asyncio.sleep(2.0)
                continue
            await asyncio.sleep(max(0.05, self.cfg.rest_poll_orderbook_s - (loop.time() - t0)))


class KalshiFeed:
    def __init__(self, hub: "MarketDataHub", client: KalshiRestClient) -> None:
        self.hub = hub
        self.client = client
        self.use_ws = bool(hub.secrets.has_kalshi and hub.settings.kalshi.use_websocket_if_credentials)

    async def run(self) -> None:
        if self.use_ws:
            from backend.ingestion.kalshi_ws import KalshiWsFeed

            log.info("kalshi feed: WebSocket (credentials present), REST polling as fallback while the WS is down")
            ws = KalshiWsFeed(self.hub)
            poller = KalshiRestPoller(self.hub, self.client, standby=lambda: ws.ws_ok)
            await asyncio.gather(ws.run(), poller.run())
        else:
            log.info("kalshi feed: REST polling (no credentials)")
            await KalshiRestPoller(self.hub, self.client).run()
