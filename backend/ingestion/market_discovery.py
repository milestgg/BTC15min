"""Finds the active KXBTC15M market and transitions automatically at close."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from typing import TYPE_CHECKING, Optional, Sequence

from backend.core.models import KalshiMarket
from backend.ingestion.kalshi_rest import KalshiRestClient

if TYPE_CHECKING:
    from backend.ingestion.hub import MarketDataHub

log = logging.getLogger(__name__)

ACTIVE_STATUSES = ("active", "open")


def select_market(markets: Sequence[KalshiMarket], now: float) -> Optional[KalshiMarket]:
    """Market with open_ts <= now < close_ts and a tradable status (earliest close wins)."""
    cands = [m for m in markets if m.open_ts <= now < m.close_ts and m.status in ACTIVE_STATUSES]
    return min(cands, key=lambda m: m.close_ts) if cands else None


class MarketDiscovery:
    STRIKE_RETRY_S = 2.0
    BOUNDARY_POLL_S = 1.0
    BOUNDARY_WINDOW_S = 3.0

    def __init__(self, hub: "MarketDataHub", client: KalshiRestClient) -> None:
        self.hub = hub
        self.client = client
        self.cfg = hub.settings.kalshi
        self._series_ok = False

    async def _ensure_series(self) -> None:
        if self._series_ok:
            return
        try:
            s = await self.client.get_series(self.cfg.series_ticker)
            self._series_ok = True
            log.info("series %s fee_type=%s fee_multiplier=%s", self.cfg.series_ticker, s.get("fee_type"), s.get("fee_multiplier"))
        except Exception as e:  # noqa: BLE001
            log.warning("series fetch failed (%r); using fee defaults", e)

    def next_delay(self, now: float) -> float:
        """Seconds to wait before the next discovery poll."""
        m = self.hub.market
        if m is None or now >= m.close_ts:
            return self.BOUNDARY_POLL_S
        if m.strike is None:
            return self.STRIKE_RETRY_S
        until_close = m.close_ts - now
        if until_close <= self.BOUNDARY_WINDOW_S:
            return self.BOUNDARY_POLL_S
        return max(0.25, min(self.cfg.discovery_poll_s, until_close - self.BOUNDARY_WINDOW_S))

    async def poll_once(self, now: Optional[float] = None) -> Optional[KalshiMarket]:
        now = self.hub.clock.now() if now is None else now
        markets = await self.client.get_markets(self.cfg.series_ticker, status="open")
        sel = select_market(markets, now)
        cur = self.hub.market
        if sel is None:
            if cur is not None and now >= cur.close_ts:
                log.info("market %s closed; waiting for next", cur.ticker)
                self.hub.clear_market()
            self.hub.touch_market(now)
            return None
        if sel.strike is None:
            # Do not publish until the strike exists (basis calibration needs it); keep retrying.
            log.info("market %s has no floor_strike yet; retrying", sel.ticker)
            if cur is not None and cur.ticker != sel.ticker and now >= cur.close_ts:
                self.hub.clear_market()
            self.hub.touch_market(now)
            return None
        if cur is None or cur.ticker != sel.ticker or cur.strike != sel.strike or cur.status != sel.status:
            self.hub.set_market(sel, now)
        else:
            self.hub.touch_market(now)
        return sel

    async def run(self) -> None:
        await self._ensure_series()
        while True:
            try:
                await self._ensure_series()
                await self.poll_once()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                log.warning("market discovery error: %r", e)
                await asyncio.sleep(2.0)
                continue
            await asyncio.sleep(self.next_delay(self.hub.clock.now()))
