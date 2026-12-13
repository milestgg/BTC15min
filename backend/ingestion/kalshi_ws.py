"""Kalshi WebSocket feed (orderbook_delta + trade). Requires API credentials (signed handshake)."""

from __future__ import annotations

import asyncio
import collections
import json
import logging
import time
from typing import TYPE_CHECKING, Optional

import websockets

from backend.core.models import KalshiTrade
from backend.ingestion.brti_feed import parse_cfb_message
from backend.ingestion.kalshi_auth import sign_ws_headers
from backend.ingestion.orderbook import KalshiOrderBook
from backend.ingestion.timeutil import fnum

if TYPE_CHECKING:
    from backend.ingestion.hub import MarketDataHub

log = logging.getLogger(__name__)


def _levels(raw) -> list[tuple[float, float]]:
    out = []
    for row in raw or []:
        try:
            out.append((float(row[0]), float(row[1])))
        except (TypeError, ValueError, IndexError):
            pass
    return out


class KalshiWsFeed:
    def __init__(self, hub: "MarketDataHub") -> None:
        self.hub = hub
        self.cfg = hub.settings.kalshi
        self.book = KalshiOrderBook()
        self.ticker: Optional[str] = None
        self.sids: dict[str, int] = {}
        self._cmd_id = 0
        self._seen: collections.deque[str] = collections.deque(maxlen=2000)
        self._seen_set: set[str] = set()
        self.snapshot_requests = 0
        self._cfb_last_seq: Optional[int] = None
        self.cfb_messages = 0
        self.ws_ok = False  # True while the authenticated connection is up (REST order-book polling stands down)

    def _next_id(self) -> int:
        self._cmd_id += 1
        return self._cmd_id

    # ------------------------------------------------------------------ commands
    def subscribe_commands(self, ticker: str) -> list[dict]:
        return [
            {"id": self._next_id(), "cmd": "subscribe",
             "params": {"channels": ["orderbook_delta"], "market_ticker": ticker, "use_yes_price": False}},
            {"id": self._next_id(), "cmd": "subscribe",
             "params": {"channels": ["trade"], "market_tickers": [ticker]}},
        ]

    def cfb_subscribe_command(self) -> dict:
        """Official raw BRTI, one value per second (docs: websockets/cfbenchmarks-value)."""
        return {"id": self._next_id(), "cmd": "subscribe",
                "params": {"channels": ["cfbenchmarks_value"], "index_ids": [self.cfg.brti_index_id]}}

    def snapshot_command(self, sid: int) -> dict:
        return {"id": self._next_id(), "cmd": "update_subscription", "params": {"sids": [sid], "action": "get_snapshot"}}

    def unsubscribe_command(self) -> Optional[dict]:
        sids = [v for k, v in self.sids.items() if k != "cfbenchmarks_value"]  # the BRTI subscription outlives markets
        if not sids:
            return None
        return {"id": self._next_id(), "cmd": "unsubscribe", "params": {"sids": sids}}

    def set_ticker(self, ticker: str) -> None:
        self.ticker = ticker
        self.book = KalshiOrderBook()
        self.sids.clear()
        self._seen.clear()
        self._seen_set.clear()

    # ------------------------------------------------------------------ message handling
    def handle_message(self, msg: dict, recv_ts: Optional[float] = None) -> Optional[dict]:
        """Returns a command to send back (e.g. get_snapshot after a gap) or None."""
        recv = time.time() if recv_ts is None else recv_ts
        mtype = msg.get("type")
        body = msg.get("msg") or {}
        if mtype == "subscribed":
            ch, sid = body.get("channel"), body.get("sid", msg.get("sid"))
            if ch and sid is not None:
                self.sids[ch] = sid
            return None
        if mtype == "cfbenchmarks_value":
            self.cfb_messages += 1
            seq = msg.get("seq")
            if isinstance(seq, int):
                if self._cfb_last_seq is not None and seq != self._cfb_last_seq + 1:
                    self.hub.health["brti"].gaps += 1  # values are self-contained; just count the gap
                self._cfb_last_seq = seq
            p = parse_cfb_message(msg, self.cfg.brti_index_id)
            if p is not None:
                self.hub.on_brti_spot(p.ts, p.value, recv, "kalshi ws cfbenchmarks_value")
                if p.window15 is not None:
                    self.hub.brti_ws_window = p.window15
            return None
        if mtype == "error":
            log.warning("kalshi ws error: %s", str(msg)[:300])
            return None
        if mtype == "orderbook_snapshot":
            if body.get("market_ticker") != self.ticker:
                return None
            self.book.apply_snapshot(
                self.ticker or "",
                _levels(body.get("yes_dollars_fp", body.get("yes_dollars"))),
                _levels(body.get("no_dollars_fp", body.get("no_dollars"))),
                int(msg.get("seq", 0)),
                recv,
            )
            if "sid" in msg:
                self.sids.setdefault("orderbook_delta", msg["sid"])
            self._publish(recv, body.get("ts_ms"))
            return None
        if mtype == "orderbook_delta":
            if body.get("market_ticker") != self.ticker:
                return None
            price, delta = fnum(body.get("price_dollars")), fnum(body.get("delta_fp"))
            side = body.get("side")
            if price is None or delta is None or side not in ("yes", "no"):
                return None
            ok = self.book.apply_delta(side, price, delta, int(msg.get("seq", 0)), recv)
            if not ok:
                self.hub.health["kalshi_book"].gaps += 1
                log.warning("kalshi ws seq gap (seq=%s); requesting snapshot", msg.get("seq"))
                self._publish(recv, None)  # publishes invalid book
                sid = msg.get("sid", self.sids.get("orderbook_delta"))
                if sid is None:
                    return None
                self.snapshot_requests += 1
                return self.snapshot_command(sid)
            self._publish(recv, body.get("ts_ms"))
            return None
        if mtype == "trade":
            if body.get("market_ticker") != self.ticker:
                return None
            tid = str(body.get("trade_id", ""))
            if tid:
                if tid in self._seen_set:
                    return None
                if len(self._seen) == self._seen.maxlen:
                    self._seen_set.discard(self._seen[0])
                self._seen.append(tid)
                self._seen_set.add(tid)
            yp = fnum(body.get("yes_price_dollars"))
            if yp is None:
                return None
            ts = (fnum(body.get("ts_ms"), recv * 1000.0) or recv * 1000.0) / 1000.0
            self.hub.on_kalshi_trade(
                KalshiTrade(ts, self.ticker or "", yp, fnum(body.get("count_fp"), 0.0) or 0.0,
                            "no" if body.get("taker_outcome_side") == "no" else "yes", tid),
                recv,
            )
        return None

    def _publish(self, recv: float, ts_ms) -> None:
        book = self.book.to_book()
        book.ts = recv
        exch = (float(ts_ms) / 1000.0) if ts_ms else None
        self.hub.on_kalshi_book(book, recv, exch)

    # ------------------------------------------------------------------ connection loop
    async def _session(self) -> bool:
        """One connection. Returns True if it was healthy for a while (reset backoff)."""
        s = self.hub.secrets
        headers = sign_ws_headers(s.kalshi_api_key_id or "", s.key_spec or "", "GET", self.cfg.ws_sign_path)
        healthy = False
        async with websockets.connect(
            self.cfg.ws_url, additional_headers=headers, open_timeout=10, ping_interval=None, max_size=None
        ) as ws:
            h = self.hub.health["kalshi_book"]
            h.connected = True
            h.detail = "ws"
            self.ws_ok = True
            log.info("kalshi ws connected")
            subscribed: Optional[str] = None
            self._cfb_last_seq = None
            if self.cfg.brti_use_ws:
                await ws.send(json.dumps(self.cfb_subscribe_command()))
                log.info("kalshi ws subscribed to cfbenchmarks_value (%s)", self.cfg.brti_index_id)
            while True:
                m = self.hub.market
                tick = m.ticker if m else None
                if tick != subscribed:
                    unsub = self.unsubscribe_command()
                    if unsub and subscribed is not None:
                        await ws.send(json.dumps(unsub))
                    if tick is not None:
                        self.set_ticker(tick)
                        for cmd in self.subscribe_commands(tick):
                            await ws.send(json.dumps(cmd))
                        log.info("kalshi ws subscribed to %s", tick)
                    else:
                        self.set_ticker("")
                    subscribed = tick
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout=1.0)
                except asyncio.TimeoutError:
                    continue
                healthy = True
                reply = self.handle_message(json.loads(raw))
                if reply:
                    await ws.send(json.dumps(reply))

    AUTH_BACKOFF_S = [5.0, 15.0, 30.0, 60.0, 120.0, 300.0]  # capped at 5 min

    @staticmethod
    def auth_status(exc: BaseException) -> Optional[int]:
        """HTTP status of a rejected WS handshake (401/403), else None."""
        resp = getattr(exc, "response", None)
        code = getattr(resp, "status_code", None)
        return code if code in (401, 403) else None

    async def run(self) -> None:
        backoff = self.cfg.reconnect_backoff_s or [1.0]
        attempt = 0
        auth_fails = 0
        h = self.hub.health["kalshi_book"]
        while True:
            healthy = False
            delay: Optional[float] = None
            try:
                await self._session()
            except asyncio.CancelledError:
                h.connected = False
                self.ws_ok = False
                raise
            except Exception as e:  # noqa: BLE001
                self.ws_ok = False
                code = self.auth_status(e)
                if code is not None:
                    auth_fails += 1
                    delay = self.AUTH_BACKOFF_S[min(auth_fails - 1, len(self.AUTH_BACKOFF_S) - 1)]
                    h.detail = f"ws auth failed ({code}); REST polling fallback"
                    if auth_fails <= 1 or auth_fails % 10 == 0:
                        log.error("Kalshi WS auth failed (%d) - check KALSHI_API_KEY_ID / key; falling back to public REST live_data "
                                  "(retrying in %.0fs)", code, delay)
                else:
                    log.warning("kalshi ws error: %r", e)
                    h.detail = f"ws error: {type(e).__name__}; REST polling fallback"
                    healthy = self.book.valid
            else:
                auth_fails = 0
            self.ws_ok = False
            h.connected = False
            h.reconnects += 1
            self.book.invalidate()
            if delay is None:
                attempt = 0 if healthy else attempt + 1
                delay = backoff[min(max(attempt - 1, 0), len(backoff) - 1)]
            await asyncio.sleep(delay)
