"""Multi-interval candle aggregation from aggressor-tagged trades."""

from __future__ import annotations

import logging
from collections import deque
from dataclasses import replace
from typing import Optional

from backend.core.models import Candle, Trade

log = logging.getLogger(__name__)


class CandleAggregator:
    def __init__(self, intervals: list[int], max_history: dict[int, int], fill_gaps: bool = True) -> None:
        self.intervals = sorted(set(int(i) for i in intervals))
        self.max_history = {int(k): int(v) for k, v in max_history.items()}
        self.fill_gaps = fill_gaps
        self._closed: dict[int, deque[Candle]] = {
            i: deque(maxlen=self.max_history.get(i, 1000)) for i in self.intervals
        }
        self._forming: dict[int, Optional[Candle]] = {i: None for i in self.intervals}
        self.dropped_out_of_order = 0
        self.late_applied = 0
        self.last_ts: float = 0.0

    # ------------------------------------------------------------------ helpers
    def _last_close(self, i: int) -> Optional[float]:
        f = self._forming[i]
        if f is not None:
            return f.close
        c = self._closed[i]
        return c[-1].close if c else None

    def _fill_between(self, i: int, last_end: int, upto_start: int, price: float) -> None:
        """Append flat closed candles for buckets [last_end, upto_start)."""
        if not self.fill_gaps:
            return
        cap = self._closed[i].maxlen or 1000
        n = (upto_start - last_end) // i
        if n > cap:  # huge gap: only keep what could survive trimming
            last_end = upto_start - cap * i
        s = last_end
        dq = self._closed[i]
        while s < upto_start:
            dq.append(Candle(s, i, price, price, price, price, closed=True))
            s += i

    def _close_forming(self, i: int) -> None:
        f = self._forming[i]
        if f is not None:
            f.closed = True
            self._closed[i].append(f)
            self._forming[i] = None

    def _advance_to(self, i: int, bucket: int) -> None:
        """Make `bucket` the forming bucket (closing/filling as needed). Does not create trades."""
        f = self._forming[i]
        if f is not None and f.start == bucket:
            return
        prev_close = self._last_close(i)
        last_end: Optional[int] = None
        if f is not None:
            last_end = f.end
            self._close_forming(i)
        elif self._closed[i]:
            last_end = self._closed[i][-1].end
        if last_end is not None and prev_close is not None and bucket > last_end:
            self._fill_between(i, last_end, bucket, prev_close)

    # ------------------------------------------------------------------ public
    def on_trade(self, t: Trade) -> None:
        if t.ts > self.last_ts:
            self.last_ts = t.ts
        for i in self.intervals:
            bucket = int(t.ts // i) * i
            f = self._forming[i]
            if f is not None and bucket < f.start:
                self._apply_late(i, bucket, t)
                continue
            if f is None or bucket > f.start:
                if f is None and self._closed[i] and bucket < self._closed[i][-1].end:
                    self._apply_late(i, bucket, t)
                    continue
                self._advance_to(i, bucket)
                f = Candle(bucket, i, t.price, t.price, t.price, t.price)
                self._forming[i] = f
            elif f.trades == 0:  # flat placeholder created by on_time(): first real trade sets OHLC
                f.open = f.high = f.low = t.price
            self._add(f, t)

    @staticmethod
    def _add(c: Candle, t: Trade) -> None:
        if t.price > c.high:
            c.high = t.price
        if t.price < c.low:
            c.low = t.price
        c.close = t.price
        c.volume += t.size
        if t.side == "buy":
            c.buy_volume += t.size
        else:
            c.sell_volume += t.size
        c.trades += 1

    def _apply_late(self, i: int, bucket: int, t: Trade) -> None:
        for c in reversed(self._closed[i]):
            if c.start == bucket:
                if t.price > c.high:
                    c.high = t.price
                if t.price < c.low:
                    c.low = t.price
                c.volume += t.size
                if t.side == "buy":
                    c.buy_volume += t.size
                else:
                    c.sell_volume += t.size
                c.trades += 1
                self.late_applied += 1
                return
            if c.start < bucket:
                break
        self.dropped_out_of_order += 1

    def on_time(self, now: float) -> None:
        """Close buckets whose end <= now even with no trades (flat fill)."""
        if now > self.last_ts:
            self.last_ts = now
        for i in self.intervals:
            bucket = int(now // i) * i
            f = self._forming[i]
            if f is not None and f.start >= bucket:
                continue
            ref = self._last_close(i)
            if ref is None:
                continue  # nothing ever traded
            if not self.fill_gaps:
                if f is not None:
                    self._close_forming(i)
                continue
            self._advance_to(i, bucket)
            self._forming[i] = Candle(bucket, i, ref, ref, ref, ref)

    def load_backfill(self, interval: int, candles: list[Candle]) -> None:
        """Merge REST history. Live-built closed candles win over backfill; the forming
        bucket and anything after it is never overwritten."""
        if interval not in self._closed or not candles:
            return
        merged: dict[int, Candle] = {}
        forming = self._forming[interval]
        for c in candles:
            if c.interval != interval:
                continue
            if forming is not None and c.start >= forming.start:
                continue
            merged[c.start] = Candle(
                c.start, interval, c.open, c.high, c.low, c.close, c.volume, 0.0, 0.0, c.trades, True
            )
        live_starts = set()
        for c in self._closed[interval]:
            merged[c.start] = c
            live_starts.add(c.start)
        ordered = [merged[k] for k in sorted(merged)]
        dq: deque[Candle] = deque(maxlen=self._closed[interval].maxlen)
        dq.extend(ordered)
        self._closed[interval] = dq
        if self.fill_gaps and forming is None and dq:
            pass  # gap to the first live trade is filled when that trade arrives

    def get(self, interval: int, limit: Optional[int] = None, include_forming: bool = True) -> list[Candle]:
        out = list(self._closed.get(interval, ()))
        if include_forming:
            f = self._forming.get(interval)
            if f is not None:
                out.append(replace(f))
        if limit is not None and limit >= 0:
            out = out[-limit:] if limit else []
        return out

    def forming(self, interval: int) -> Optional[Candle]:
        f = self._forming.get(interval)
        return replace(f) if f is not None else None
