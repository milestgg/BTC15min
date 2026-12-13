"""Coinbase Advanced Trade public REST: historical candles for startup backfill."""

from __future__ import annotations

import logging
from typing import Optional

import httpx

from backend.core.models import Candle

log = logging.getLogger(__name__)

GRANULARITY_SECONDS = {
    "ONE_MINUTE": 60,
    "FIVE_MINUTE": 300,
    "FIFTEEN_MINUTE": 900,
    "THIRTY_MINUTE": 1800,
    "ONE_HOUR": 3600,
}


def parse_candles(payload: dict, interval: int) -> list[Candle]:
    """Parse {"candles":[{start,low,high,open,close,volume}]} (strings, newest first) -> oldest first."""
    out: list[Candle] = []
    for c in payload.get("candles", []) or []:
        try:
            out.append(
                Candle(
                    start=int(c["start"]),
                    interval=interval,
                    open=float(c["open"]),
                    high=float(c["high"]),
                    low=float(c["low"]),
                    close=float(c["close"]),
                    volume=float(c.get("volume", 0.0) or 0.0),
                    closed=True,
                )
            )
        except (KeyError, TypeError, ValueError):
            continue
    out.sort(key=lambda c: c.start)
    return out


async def fetch_candles(
    rest_url: str,
    product_id: str,
    granularity: str,
    end: float,
    limit: int = 300,
    client: Optional[httpx.AsyncClient] = None,
    timeout: float = 10.0,
) -> list[Candle]:
    """Fetch up to `limit` (<=350) candles ending at `end`, sorted oldest->newest.
    Raises httpx errors to the caller (which decides whether to retry)."""
    interval = GRANULARITY_SECONDS[granularity]
    limit = min(int(limit), 350)
    start = int(end) - limit * interval
    url = f"{rest_url.rstrip('/')}/market/products/{product_id}/candles"
    params = {"start": str(start), "end": str(int(end)), "granularity": granularity, "limit": str(limit)}
    own = client is None
    c = client or httpx.AsyncClient(timeout=timeout)
    try:
        r = await c.get(url, params=params)
        r.raise_for_status()
        return parse_candles(r.json(), interval)
    finally:
        if own:
            await c.aclose()
