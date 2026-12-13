"""Coinbase Advanced Trade WebSocket feed (two connections, see ARCHITECTURE §1)."""

from __future__ import annotations

import asyncio
import collections
import json
import logging
import time
from typing import TYPE_CHECKING, Any, Optional

import httpx
import websockets

from backend.core.models import Trade
from backend.ingestion.coinbase_rest import GRANULARITY_SECONDS, fetch_candles
from backend.ingestion.orderbook import L2OrderBook
from backend.ingestion.timeutil import fnum, parse_rfc3339

if TYPE_CHECKING:
    from backend.ingestion.hub import MarketDataHub

log = logging.getLogger(__name__)

BOOK_PUBLISH_MIN_INTERVAL_S = 0.1


class CoinbaseFeed:
    """conn "l2": level2 + heartbeats.  conn "trades": market_trades + ticker + heartbeats."""

    def __init__(self, hub: "MarketDataHub") -> None:
        self.hub = hub
        self.cfg = hub.settings.coinbase
        self.book = L2OrderBook()
        self._seq: dict[str, Optional[int]] = {"l2": None, "trades": None}
        self._seen_ids: collections.deque[str] = collections.deque(maxlen=5000)
        self._seen_set: set[str] = set()
        self._book_dirty = False
        self._last_book_pub = 0.0
        self.messages = 0

    # ------------------------------------------------------------------ message handling
    def reset_connection(self, conn: str) -> None:
        self._seq[conn] = None
        if conn == "l2":
            self.book.clear()
            self._book_dirty = False

    def handle_message(self, conn: str, msg: dict, recv_ts: Optional[float] = None) -> bool:
        """Process one decoded envelope. Returns False if the connection must be dropped
        and re-established (sequence gap, crossed book, server error)."""
        recv = time.time() if recv_ts is None else recv_ts
        if msg.get("type") == "error" or msg.get("channel") == "error":
            log.warning("coinbase[%s] error message: %s", conn, str(msg)[:300])
            return False
        channel = msg.get("channel")
        seq = msg.get("sequence_num")
        if seq is not None:
            last = self._seq[conn]
            if last is not None and seq != last + 1:
                self._on_gap(conn, last, seq)
                return False
            self._seq[conn] = seq
        self.messages += 1
        events = msg.get("events") or []
        env_ts = parse_rfc3339(msg.get("timestamp"))
        if channel == "l2_data":
            return self._handle_l2(events, recv, env_ts)
        if channel == "market_trades":
            self._handle_trades(events, recv)
        elif channel == "ticker":
            self._handle_ticker(events, recv)
        elif channel == "heartbeats":
            self._handle_heartbeat(conn, recv, env_ts)
        return True

    def _on_gap(self, conn: str, last: int, seq: int) -> None:
        log.warning("coinbase[%s] sequence gap %s -> %s; resyncing", conn, last, seq)
        for name in ("coinbase_l2", "coinbase_trades"):
            if (conn == "l2") == (name == "coinbase_l2"):
                self.hub.health[name].gaps += 1
        if conn == "l2":
            self.book.invalidate()
            self._publish_book(time.time() if self.hub.mode == "live" else self.hub.clock.now(), force=True)

    def _handle_l2(self, events: list[dict], recv: float, env_ts: Optional[float]) -> bool:
        ev_ts: Optional[float] = env_ts
        for ev in events:
            if ev.get("product_id") not in (None, self.cfg.product_id):
                continue
            updates = ev.get("updates") or []
            if ev.get("type") == "snapshot":
                bids = [(float(u["price_level"]), float(u["new_quantity"])) for u in updates if u.get("side") == "bid"]
                asks = [(float(u["price_level"]), float(u["new_quantity"])) for u in updates if u.get("side") in ("offer", "ask")]
                self.book.apply_snapshot(bids, asks, recv)
                self._book_dirty = True
                self._publish_book(recv, ev_ts, force=True)
                continue
            for u in updates:
                t = parse_rfc3339(u.get("event_time"))
                if t is not None:
                    ev_ts = t
                side = "bid" if u.get("side") == "bid" else "ask"
                self.book.apply_update(side, float(u["price_level"]), float(u["new_quantity"]), recv, check=False)
            self._book_dirty = True
        self.book.check_crossed()  # only after the whole batch: intra-batch ordering can transiently cross
        if not self.book.valid and self._seq["l2"] is not None and self.book.bids:
            # crossed book => state corrupt; resync via reconnect
            log.warning("coinbase L2 book crossed; resyncing")
            self.hub.health["coinbase_l2"].gaps += 1
            self._publish_book(recv, ev_ts, force=True)
            return False
        self._publish_book(recv, ev_ts)
        return True

    def _publish_book(self, recv: float, exch_ts: Optional[float] = None, force: bool = False) -> None:
        if not force and (not self._book_dirty or recv - self._last_book_pub < BOOK_PUBLISH_MIN_INTERVAL_S):
            return
        self._last_book_pub = recv
        self._book_dirty = False
        snap = self.book.snapshot(self.cfg.book_snapshot_depth)
        snap.ts = recv
        self.hub.on_btc_book(snap, recv, exch_ts)

    def _handle_trades(self, events: list[dict], recv: float) -> None:
        for ev in events:
            for tr in ev.get("trades") or []:
                tid = str(tr.get("trade_id", ""))
                if tid:
                    if tid in self._seen_set:
                        continue
                    if len(self._seen_ids) == self._seen_ids.maxlen:
                        self._seen_set.discard(self._seen_ids[0])
                    self._seen_ids.append(tid)
                    self._seen_set.add(tid)
                ts = parse_rfc3339(tr.get("time")) or recv
                maker = str(tr.get("side", "")).upper()
                side = "buy" if maker == "SELL" else "sell"  # aggressor = opposite of maker
                self.hub.on_btc_trade(
                    Trade(ts, float(tr["price"]), float(tr["size"]), side, tid, "coinbase"), recv, ts
                )

    def _handle_ticker(self, events: list[dict], recv: float) -> None:
        for ev in events:
            for tk in ev.get("tickers") or []:
                self.hub.on_btc_ticker(fnum(tk.get("best_bid")), fnum(tk.get("best_ask")))

    def _handle_heartbeat(self, conn: str, recv: float, env_ts: Optional[float]) -> None:
        name = "coinbase_l2" if conn == "l2" else "coinbase_trades"
        h = self.hub.health[name]
        h.last_msg_ts = recv
        h.stale = False
        if env_ts is not None:
            h.latency_ms = (recv - env_ts) * 1000.0
            self.hub.offsets.update(name, recv, env_ts)
        if conn == "l2":
            self._publish_book(recv, env_ts)

    # ------------------------------------------------------------------ connection loops
    def _subscriptions(self, conn: str) -> list[dict]:
        pid = [self.cfg.product_id]
        if conn == "l2":
            chans = [("level2", pid), ("heartbeats", None)]
        else:
            chans = [("market_trades", pid), ("ticker", pid), ("heartbeats", None)]
        out = []
        for ch, pids in chans:
            m: dict[str, Any] = {"type": "subscribe", "channel": ch}
            if pids:
                m["product_ids"] = pids
            out.append(m)
        return out

    async def _run_conn(self, conn: str) -> None:
        name = "coinbase_l2" if conn == "l2" else "coinbase_trades"
        backoff = self.cfg.reconnect_backoff_s or [1.0]
        attempt = 0
        while True:
            h = self.hub.health[name]
            stable = False
            try:
                async with websockets.connect(self.cfg.ws_url, open_timeout=10, ping_interval=20, max_size=None) as ws:
                    self.reset_connection(conn)
                    for sub in self._subscriptions(conn):
                        await ws.send(json.dumps(sub))
                    h.connected = True
                    h.detail = ""
                    log.info("coinbase[%s] connected", conn)
                    async for raw in ws:
                        stable = True
                        msg = json.loads(raw)
                        if not self.handle_message(conn, msg):
                            break
            except asyncio.CancelledError:
                h.connected = False
                raise
            except Exception as e:  # noqa: BLE001
                log.warning("coinbase[%s] connection error: %r", conn, e)
                h.detail = f"error: {type(e).__name__}"
            h.connected = False
            h.reconnects += 1
            if conn == "l2":
                self.book.invalidate()
                self._publish_book(time.time(), force=True)
            attempt = 0 if stable else attempt + 1
            delay = backoff[min(max(attempt - 1, 0), len(backoff) - 1)] if attempt else backoff[0]
            log.info("coinbase[%s] reconnecting in %.1fs", conn, delay)
            await asyncio.sleep(delay)

    async def backfill(self) -> None:
        """Load 1m/5m/15m history so indicators work immediately. Retries a few times."""
        now = time.time()
        async with httpx.AsyncClient(timeout=10.0) as client:
            for gran, limit in self.cfg.backfill_limits.items():
                interval = GRANULARITY_SECONDS.get(gran)
                if interval is None:
                    continue
                for attempt in range(3):
                    try:
                        candles = await fetch_candles(self.cfg.rest_url, self.cfg.product_id, gran, now, limit, client)
                        candles = [c for c in candles if c.end <= now]  # drop the in-progress bucket
                        self.hub.candles.load_backfill(interval, candles)
                        log.info("coinbase backfill %s: %d candles", gran, len(candles))
                        break
                    except Exception as e:  # noqa: BLE001
                        log.warning("coinbase backfill %s failed (%r), attempt %d", gran, e, attempt + 1)
                        await asyncio.sleep(1.5 * (attempt + 1))

    async def run(self) -> None:
        tasks = [
            asyncio.create_task(self._run_conn("l2")),
            asyncio.create_task(self._run_conn("trades")),
            asyncio.create_task(self.backfill()),
        ]
        try:
            await asyncio.gather(*tasks)
        finally:
            for t in tasks:
                t.cancel()
