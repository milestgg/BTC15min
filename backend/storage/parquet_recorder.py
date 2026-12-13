"""Raw market event recording to parquet + chronological replay iterator.

Layout: <root>/<kind>/date=YYYY-MM-DD/part-<epoch_ms>-<n>.parquet ; columns ts f64, kind str, payload str(JSON).
"""

from __future__ import annotations

import heapq
import json
import logging
import threading
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Iterator, Optional

import pyarrow as pa
import pyarrow.parquet as pq

log = logging.getLogger(__name__)

KINDS = ("btc_trade", "btc_book", "kalshi_market", "kalshi_book", "kalshi_trade", "brti_avg60", "brti_spot", "kalshi_settlement")
_SCHEMA = pa.schema([("ts", pa.float64()), ("kind", pa.string()), ("payload", pa.string())])


def _date_str(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")


class RawEventRecorder:
    def __init__(self, root: str = "data/raw", flush_every_s: float = 5.0, flush_rows: int = 2000, background: bool = True) -> None:
        self.root = Path(root)
        self.flush_every_s = flush_every_s
        self.flush_rows = flush_rows
        self._buf: dict[str, list[tuple[float, str]]] = defaultdict(list)
        self._rows = 0
        self._last_flush = time.monotonic()
        self._lock = threading.Lock()
        self._part = 0
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._background = background
        self.rows_written = 0

    def as_listener(self) -> Callable[[str, dict], None]:
        """Adapter for MarketDataHub.add_event_listener."""
        return lambda kind, payload: self.record(kind, float(payload.get("ts", time.time())), payload)

    def record(self, kind: str, ts: float, payload: dict) -> None:
        line = json.dumps(payload, separators=(",", ":"), default=str)
        do_flush = False
        with self._lock:
            self._buf[kind].append((ts, line))
            self._rows += 1
            if self._rows >= self.flush_rows or time.monotonic() - self._last_flush >= self.flush_every_s:
                do_flush = True
        if self._background and self._thread is None:
            self._start_thread()
        if do_flush:
            self.flush()

    def _start_thread(self) -> None:
        with self._lock:
            if self._thread is not None:
                return
            self._thread = threading.Thread(target=self._loop, name="raw-recorder", daemon=True)
            self._thread.start()

    def _loop(self) -> None:
        while not self._stop.wait(self.flush_every_s):
            try:
                self.flush()
            except Exception:  # noqa: BLE001
                log.exception("raw recorder flush failed")

    def flush(self) -> None:
        with self._lock:
            buf, self._buf = self._buf, defaultdict(list)
            self._rows = 0
            self._last_flush = time.monotonic()
        for kind, rows in buf.items():
            by_date: dict[str, list[tuple[float, str]]] = defaultdict(list)
            for ts, line in rows:
                by_date[_date_str(ts)].append((ts, line))
            for date, items in by_date.items():
                d = self.root / kind / f"date={date}"
                d.mkdir(parents=True, exist_ok=True)
                with self._lock:
                    self._part += 1
                    n = self._part
                path = d / f"part-{int(time.time() * 1000)}-{n}.parquet"
                table = pa.table(
                    {"ts": [t for t, _ in items], "kind": [kind] * len(items), "payload": [l for _, l in items]},
                    schema=_SCHEMA,
                )
                pq.write_table(table, path)
                self.rows_written += len(items)

    def close(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
        self.flush()


def _kind_rows(root: Path, kind: str, start: Optional[float], end: Optional[float]) -> Iterator[tuple[float, str, dict]]:
    kdir = root / kind
    if not kdir.exists():
        return
    lo = _date_str(start) if start is not None else None
    hi = _date_str(end) if end is not None else None
    rows: list[tuple[float, str]] = []
    for ddir in sorted(kdir.glob("date=*")):
        date = ddir.name.split("=", 1)[1]
        if (lo and date < lo) or (hi and date > hi):
            continue
        for f in sorted(ddir.glob("*.parquet")):
            try:
                t = pq.read_table(f)
            except Exception:  # noqa: BLE001 - partially written / corrupt part
                log.warning("skipping unreadable parquet part %s", f)
                continue
            ts_col, payload_col = t.column("ts").to_pylist(), t.column("payload").to_pylist()
            for ts, p in zip(ts_col, payload_col):
                if (start is not None and ts < start) or (end is not None and ts > end):
                    continue
                rows.append((ts, p))
    rows.sort(key=lambda r: r[0])
    for ts, p in rows:
        yield ts, kind, json.loads(p)


def iter_raw_events(
    root: str, start: Optional[float] = None, end: Optional[float] = None, kinds: Optional[tuple[str, ...]] = None
) -> Iterator[tuple[float, str, dict]]:
    """All recorded events within [start, end], merged chronologically across kinds (optionally only `kinds`). Read-only."""
    r = Path(root)
    found = [p.name for p in r.iterdir() if p.is_dir()] if r.exists() else []
    kinds = [k for k in found if k in kinds] if kinds is not None else found
    streams = [_kind_rows(r, k, start, end) for k in sorted(kinds)]
    return heapq.merge(*streams, key=lambda x: x[0])
