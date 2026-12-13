"""Order books: Coinbase L2 (full depth, absolute sizes) and Kalshi (bids only per side)."""

from __future__ import annotations

import heapq
from typing import Literal

from backend.core.models import BookSnapshot, KalshiBook, PriceLevel


class L2OrderBook:
    """Coinbase level-2 book. `valid` turns False on a crossed book or an explicit invalidation
    and stays False until the next snapshot."""

    def __init__(self) -> None:
        self.bids: dict[float, float] = {}
        self.asks: dict[float, float] = {}
        self.valid: bool = False
        self.ts: float = 0.0
        self.sequence: int = 0
        self.crossed_count: int = 0

    def apply_snapshot(self, bids: list[PriceLevel], asks: list[PriceLevel], ts: float) -> None:
        self.bids = {float(p): float(s) for p, s in bids if s > 0}
        self.asks = {float(p): float(s) for p, s in asks if s > 0}
        self.ts = ts
        self.sequence += 1
        self.valid = True
        self._check_crossed()

    def apply_update(self, side: Literal["bid", "ask"], price: float, size: float, ts: float, check: bool = True) -> None:
        book = self.bids if side == "bid" else self.asks
        if size <= 0:
            book.pop(price, None)
        else:
            book[price] = size
        self.ts = ts
        self.sequence += 1
        if check and self.valid and size > 0:
            self._check_crossed()

    def check_crossed(self) -> bool:
        """Call after a batch of updates (check=False); True if the book is (still) valid."""
        if self.valid:
            self._check_crossed()
        return self.valid

    def _check_crossed(self) -> None:
        if self.bids and self.asks and max(self.bids) >= min(self.asks):
            self.valid = False
            self.crossed_count += 1

    def invalidate(self) -> None:
        self.valid = False

    def clear(self) -> None:
        self.bids.clear()
        self.asks.clear()
        self.valid = False

    def snapshot(self, depth: int) -> BookSnapshot:
        bids = heapq.nlargest(depth, self.bids.items(), key=lambda kv: kv[0])
        asks = heapq.nsmallest(depth, self.asks.items(), key=lambda kv: kv[0])
        return BookSnapshot(self.ts, bids, asks, self.sequence, self.valid)


class KalshiOrderBook:
    """Kalshi book from snapshot + seq-contiguous deltas. Inputs may be ascending or descending."""

    def __init__(self) -> None:
        self.ticker: str = ""
        self.yes: dict[float, float] = {}
        self.no: dict[float, float] = {}
        self.seq: int = 0
        self.ts: float = 0.0
        self.valid: bool = False

    def apply_snapshot(self, ticker: str, yes: list[PriceLevel], no: list[PriceLevel], seq: int, ts: float) -> None:
        self.ticker = ticker
        self.yes = {round(float(p), 4): float(s) for p, s in yes if s > 0}
        self.no = {round(float(p), 4): float(s) for p, s in no if s > 0}
        self.seq = seq
        self.ts = ts
        self.valid = True

    def apply_delta(self, side: Literal["yes", "no"], price: float, delta: float, seq: int, ts: float) -> bool:
        """Returns False on a sequence gap (book marked invalid until a new snapshot)."""
        if not self.valid and self.seq == 0 and not self.yes and not self.no:
            return False  # no snapshot yet
        if seq != self.seq + 1:
            self.valid = False
            return False
        book = self.yes if side == "yes" else self.no
        p = round(float(price), 4)
        new = book.get(p, 0.0) + float(delta)
        if new <= 1e-9:
            book.pop(p, None)
        else:
            book[p] = new
        self.seq = seq
        self.ts = ts
        return True

    def invalidate(self) -> None:
        self.valid = False

    def to_book(self) -> KalshiBook:
        yes = sorted(self.yes.items(), key=lambda kv: -kv[0])
        no = sorted(self.no.items(), key=lambda kv: -kv[0])
        return KalshiBook(self.ticker, self.ts, yes, no, self.seq, self.valid)
