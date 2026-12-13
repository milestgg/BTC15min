"""Feed health helpers: touch on message, stale refresh, EWMA clock offset per feed."""

from __future__ import annotations

from typing import Optional

from backend.core.models import FeedHealth

FEED_NAMES = ("coinbase_l2", "coinbase_trades", "kalshi_market", "kalshi_book", "brti")


def new_health_map(detail: str = "") -> dict[str, FeedHealth]:
    return {n: FeedHealth(name=n, detail=detail) for n in FEED_NAMES}


class ClockOffsetTracker:
    """EWMA of (local_recv - exchange_ts) per feed, in ms. Positive => local clock ahead
    (or network latency). Latency itself is the instantaneous value; the offset smooths it."""

    def __init__(self, alpha: float = 0.05) -> None:
        self.alpha = alpha
        self.offset_ms: dict[str, float] = {}

    def update(self, feed: str, local_ts: float, exchange_ts: Optional[float]) -> Optional[float]:
        if exchange_ts is None:
            return None
        lat = (local_ts - exchange_ts) * 1000.0
        prev = self.offset_ms.get(feed)
        self.offset_ms[feed] = lat if prev is None else prev + self.alpha * (lat - prev)
        return lat


def touch(
    h: FeedHealth,
    local_ts: float,
    exchange_ts: Optional[float] = None,
    tracker: Optional[ClockOffsetTracker] = None,
) -> None:
    h.last_msg_ts = local_ts
    h.stale = False
    if exchange_ts is not None:
        lat = (local_ts - exchange_ts) * 1000.0
        h.latency_ms = lat
        if tracker is not None:
            tracker.update(h.name, local_ts, exchange_ts)


def refresh_stale(health: dict[str, FeedHealth], now: float, stale_after: dict[str, float], default: float = 5.0) -> None:
    """Recompute `stale` for every feed from last_msg_ts."""
    for name, h in health.items():
        limit = stale_after.get(name, default)
        h.stale = h.last_msg_ts is None or (now - h.last_msg_ts) > limit
