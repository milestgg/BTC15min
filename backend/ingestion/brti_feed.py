"""Official BRTI (CF Benchmarks Bitcoin Real-Time Index) data, as exposed by Kalshi.

Kalshi KXBTC15M settles on BRTI: YES iff the simple average of the 60 one-second BRTI values before close is >=
floor_strike (= the same 60 s average before open). Two official sources (verified 2026-12-12):

1. REST `GET {rest}/live_data/events/{event_ticker}` (public, no auth). `details.timeseries = [{"t": unix_ms, "v": float}]`,
   3601 points 1 s apart covering the last hour. Each `v` is the ROLLING 60-SECOND AVERAGE of BRTI ending at t, i.e. the mean
   of the per-second BRTI values stamped t-59 .. t. Checked against settled markets: v at close-1 s == expiration_value and
   v at open-1 s == floor_strike, both to the cent. Polled latency of the newest point is ~1-3 s.
   -> `BrtiRestFeed` -> `hub.on_brti_avg60`. CROSS-CHECK / settlement verification only: it is never a price for any decision.
2. WebSocket channel `cfbenchmarks_value` (needs Kalshi API credentials): the raw per-second BRTI value in `msg.data`, the raw
   CF Benchmarks JSON frame as a string `{"type":"value","id":"BRTI","time":<unix ms>,"value":"68000.12"}`.
   Subscribed by `KalshiWsFeed` (same connection) with `index_ids: ["BRTI"]`; parsed here (`parse_cfb_message`) ->
   `hub.on_brti_spot`. THIS is "the price": every candle, level, target, fair value and exit check is built on these raw prints.

There is no other free/public BRTI feed. CF Benchmarks' own website must not be scraped.

`MockBrtiFeed` is the synthetic counterpart used in mock mode (clearly labeled MOCK).
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import random
import re
import time
from datetime import datetime, timedelta
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Optional

import httpx

from backend.core.models import KalshiMarket
from backend.ingestion.timeutil import fnum

if TYPE_CHECKING:
    from backend.ingestion.hub import MarketDataHub
    from backend.ingestion.kalshi_rest import KalshiRestClient
    from backend.ingestion.mock_feeds import MockBtcFeed

log = logging.getLogger(__name__)

AVG_WINDOW_S = 60


# --------------------------------------------------------------------------- pure parsers
@dataclass(slots=True)
class LiveData:
    event_ticker: str
    maturity_ts: Optional[float]
    points: list[tuple[int, float]]  # (unix second, rolling 60 s BRTI average ending at that second)


def parse_live_data(resp: dict) -> LiveData:
    """Parse `GET /live_data/events/{event_ticker}`. Raises ValueError when the shape is unexpected."""
    ld = (resp or {}).get("live_data")
    if not isinstance(ld, dict):
        raise ValueError("no live_data object")
    d = ld.get("details")
    if not isinstance(d, dict):
        raise ValueError("no live_data.details")
    pts: list[tuple[int, float]] = []
    for row in d.get("timeseries") or []:
        try:
            t, v = float(row["t"]), float(row["v"])
        except (KeyError, TypeError, ValueError):
            continue
        if math.isfinite(v) and v > 0:
            pts.append((int(round(t / 1000.0)), v))
    mt = fnum(d.get("maturity_ts_ms"))
    return LiveData(str(d.get("event_ticker", "")), None if mt is None else mt / 1000.0, pts)


@dataclass(slots=True)
class BrtiPrint:
    index_id: str
    ts: float  # CF Benchmarks timestamp of the value (unix seconds)
    value: float
    received_at: Optional[float]  # when Kalshi received the upstream frame (unix seconds)
    avg_60s: Optional[float] = None  # Kalshi's own trailing average over [ts-60 s, ts) (not the live_data convention)
    window15: Optional[dict] = None  # last_60s_windowed_average_15min (only in the final minute before :00/:15/:30/:45)


def _ms_to_s(x: Any) -> Optional[float]:
    v = fnum(x)
    if v is None:
        return None
    return v / 1000.0 if v > 1e11 else v


def parse_cfb_message(msg: dict, index_id: str = "BRTI") -> Optional[BrtiPrint]:
    """Parse a `cfbenchmarks_value` WS message. `msg.msg.data` is the raw CF frame AS A STRING:
    {"type":"value","id":"BRTI","time":1710000000123,"value":"68000.12"}. Returns None for other indices / bad frames."""
    body = msg.get("msg") if isinstance(msg, dict) else None
    if not isinstance(body, dict):
        return None
    if body.get("index_id", index_id) != index_id:
        return None
    raw = body.get("data")
    frame: Any = raw
    if isinstance(raw, (str, bytes)):
        try:
            frame = json.loads(raw)
        except (TypeError, ValueError):
            return None
    if not isinstance(frame, dict):
        return None
    if frame.get("type", "value") != "value" or frame.get("id", index_id) != index_id:
        return None
    value = fnum(frame.get("value"))
    ts = _ms_to_s(frame.get("time"))
    recv_at = _ms_to_s(body.get("received_at"))
    if ts is None:
        ts = recv_at
    if value is None or ts is None or not math.isfinite(value) or value <= 0:
        return None
    avg = body.get("avg_60s_data")
    w15 = body.get("last_60s_windowed_average_15min")
    return BrtiPrint(
        index_id,
        ts,
        value,
        recv_at,
        fnum(avg.get("value")) if isinstance(avg, dict) else None,
        _norm_window(w15) if isinstance(w15, dict) else None,
    )


def _norm_window(w: dict) -> dict:
    return {
        "value": fnum(w.get("value")),
        "window_size": int(fnum(w.get("window_size"), 0) or 0),
        "window_start_ts_ms": fnum(w.get("window_start_ts_ms")),
        "window_end_ts_exclusive": fnum(w.get("window_end_ts_exclusive")),
    }


_EVENT_RE = re.compile(r"^(?P<pre>.*-)(?P<dt>\d{2}[A-Z]{3}\d{6})$")


def shift_event_ticker(event: str, minutes: int) -> Optional[str]:
    """KXBTC15M-26DEC121130 -> KXBTC15M-26DEC121145 (the wall-clock stamp in the ticker is exchange-local time, so a plain
    datetime shift is enough). None if the ticker does not look like that."""
    m = _EVENT_RE.match(event or "")
    if not m:
        return None
    try:
        dt = datetime.strptime(m.group("dt"), "%y%b%d%H%M") + timedelta(minutes=minutes)
    except ValueError:
        return None
    return m.group("pre") + dt.strftime("%y%b%d%H%M").upper()


def round2(v: float) -> float:
    """Round to 2 dp like Kalshi (half up) while ignoring binary float noise such as 48187.374999999956."""
    return math.floor(v * 100.0 + 0.5 + 1e-6) / 100.0


# --------------------------------------------------------------------------- REST (live_data) feed
class BrtiRestFeed:
    """Polls Kalshi live_data for the current market's event every `kalshi.brti_poll_s`; exponential backoff on 429/5xx."""

    def __init__(self, hub: "MarketDataHub", client: "KalshiRestClient") -> None:
        self.hub = hub
        self.client = client
        self.cfg = hub.settings.kalshi
        self._event: Optional[str] = None
        self._event_close: Optional[float] = None
        self._synced_event: Optional[str] = None
        self.failures = 0
        self.last_error = ""
        self.polls = 0

    def event_ticker(self) -> Optional[str]:
        """Event to poll: the current market's. live_data is a trailing-hour BRTI series that stops at an event's maturity, so
        between close and the discovery of the next market we poll the next 15-minute event (derived from the ticker) to keep
        the official average flowing across the rollover."""
        m = self.hub.market
        now = self.hub.clock.now()
        if m is not None and m.event_ticker:
            self._event = m.event_ticker
            self._event_close = m.close_ts
        if self._event is not None and self._event_close is not None and now >= self._event_close:
            n = int((now - self._event_close) // 900) + 1
            nxt = shift_event_ticker(self._event, 15 * n)
            if nxt:
                return nxt
        return self._event

    async def poll_once(self, event: Optional[str] = None) -> int:
        event = event or self.event_ticker()
        if not event:
            return 0
        resp = await self.client.get_live_data(event)
        recv = self.hub.clock.now()
        ld = parse_live_data(resp)
        pts = ld.points
        if self._synced_event == event and pts:
            cut = pts[-1][0] - 10  # incremental: the history is already known; keep a small overlap
            pts = [p for p in pts if p[0] >= cut]
        self._synced_event = event
        self.polls += 1
        self.failures = 0
        return self.hub.on_brti_avg60(pts, recv, "live_data polling")

    def backoff_delay(self, exc: Optional[BaseException] = None) -> float:
        base = max(0.2, self.cfg.brti_poll_s)
        d = min(self.cfg.brti_backoff_max_s, base * (2 ** min(self.failures, 8)))
        if isinstance(exc, httpx.HTTPStatusError):
            ra = exc.response.headers.get("Retry-After")
            if ra:
                try:
                    d = max(d, min(float(ra), self.cfg.brti_backoff_max_s))
                except ValueError:
                    pass
        return d

    async def run(self) -> None:
        loop = asyncio.get_running_loop()
        while True:
            t0 = loop.time()
            if self.event_ticker() is None:
                await asyncio.sleep(0.5)
                continue
            try:
                await self.poll_once()
                delay = max(0.05, self.cfg.brti_poll_s - (loop.time() - t0))
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                self.failures += 1
                self.last_error = repr(e)
                delay = self.backoff_delay(e)
                level = logging.WARNING if self.failures in (1, 5) or self.failures % 30 == 0 else logging.DEBUG
                log.log(level, "live_data poll failed (%d in a row): %r; retry in %.1fs", self.failures, e, delay)
            await asyncio.sleep(delay)


# --------------------------------------------------------------------------- settlement reconciliation
class SettlementChecker:
    """After a market closes, poll GET /markets/{ticker} until Kalshi reports `result` / `expiration_value`."""

    POLL_S = 10.0
    START_DELAY_S = 20.0

    def __init__(self, hub: "MarketDataHub", client: "KalshiRestClient") -> None:
        self.hub = hub
        self.client = client
        self.cfg = hub.settings.kalshi
        self.pending: dict[str, float] = {}  # ticker -> close_ts

    def note_market(self, m: Optional[KalshiMarket]) -> None:
        if m is not None and not m.is_mock and m.ticker not in self.hub.settlements:
            self.pending.setdefault(m.ticker, m.close_ts)

    async def check(self, now: float) -> None:
        for tk, close in list(self.pending.items()):
            if now < close + self.START_DELAY_S:
                continue
            if now > close + self.cfg.settlement_check_timeout_s:
                self.pending.pop(tk, None)
                continue
            raw = await self.client.get_market_raw(tk)
            result = str(raw.get("result") or "").lower()
            ev = fnum(raw.get("expiration_value"))
            if result in ("yes", "no") or (ev is not None and str(raw.get("status", "")).lower() in ("settled", "finalized")):
                self.hub.on_settlement_result(tk, ev, result)
                log.info("official settlement %s: result=%s expiration_value=%s", tk, result or "?", ev)
                self.pending.pop(tk, None)

    async def run(self) -> None:
        while True:
            try:
                self.note_market(self.hub.market)
                await self.check(self.hub.clock.now())
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                log.debug("settlement check failed: %r", e)
            await asyncio.sleep(self.POLL_S)


# --------------------------------------------------------------------------- MOCK
class MockBrtiFeed:
    """SYNTHETIC BRTI for mock mode. BRTI(s) = mock Coinbase mid + slowly varying basis + small per-second idiosyncratic
    noise. Publishes the rolling 60 s average (like live_data) and raw per-second values (like the WS channel) with ~1 s
    latency. The mock market strike is avg60(open-1 s) and the mock settlement is avg60(close-1 s): the same
    consistency property as the real Kalshi data."""

    LATENCY_S = 1
    IDIO_SD = 0.6

    def __init__(self, hub: "MarketDataHub", btc: "MockBtcFeed", seed: int = 7) -> None:
        self.hub = hub
        self.btc = btc
        self.seed = seed
        self.by_sec: dict[int, float] = {}
        self.publish_spot = True
        self._published_to: Optional[int] = None
        self._settled: set[str] = set()
        self._markets: dict[str, tuple[float, float]] = {}
        hub.health["brti"].detail = "MOCK DATA"

    # BRTI value stamped second s (deterministic once the underlying model has reached s)
    def value_at(self, s: int) -> Optional[float]:
        if s in self.by_sec:
            return self.by_sec[s]
        model = self.btc.model
        if not model.ref_hist or model.ref_hist[-1][0] < s:
            return None
        best: Optional[float] = None
        for t, v in reversed(model.ref_hist):
            if t <= s + 0.999:
                best = v
                break
        if best is None:
            return None
        v = best + random.Random(self.seed * 1_000_003 + s).gauss(0.0, self.IDIO_SD)
        self.by_sec[s] = v
        if len(self.by_sec) > 5000:
            for k in sorted(self.by_sec)[:1000]:
                del self.by_sec[k]
        return v

    def avg60_at(self, s: int, min_count: int = 48) -> Optional[float]:
        vals = [v for v in (self.value_at(x) for x in range(s - AVG_WINDOW_S + 1, s + 1)) if v is not None]
        if len(vals) < min_count:
            return None
        return round(sum(vals) / len(vals), 6)

    def prefill(self) -> None:
        model = self.btc.model
        if not model.ref_hist:
            return
        end = int(model.ref_hist[-1][0]) - self.LATENCY_S
        start = int(model.ref_hist[0][0]) + AVG_WINDOW_S
        pts = []
        now = self.hub.clock.now()
        for s in range(start, end + 1):
            a = self.avg60_at(s, AVG_WINDOW_S)
            if a is not None:
                pts.append((s, a))
            if self.publish_spot:
                v = self.value_at(s)
                if v is not None:
                    self.hub.on_brti_spot(float(s), v, now, "MOCK DATA", emit=False)  # synthetic history for the mock candles
        self.hub.on_brti_avg60(pts, now, "MOCK DATA")
        self._published_to = end

    def settlement_value(self, close_ts: float) -> Optional[float]:
        a = self.avg60_at(int(close_ts) - 1, AVG_WINDOW_S)
        return None if a is None else round2(a)

    async def run(self) -> None:
        h = self.hub
        h.health["brti"].connected = True
        self.prefill()
        while True:
            await asyncio.sleep(0.25)
            now = time.time()
            target = int(math.floor(now)) - self.LATENCY_S
            s = (self._published_to + 1) if self._published_to is not None else target
            while s <= target:
                a = self.avg60_at(s, 30)
                if a is not None:
                    h.on_brti_avg60([(s, a)], now, "MOCK DATA")
                if self.publish_spot:
                    v = self.value_at(s)
                    if v is not None:
                        h.on_brti_spot(float(s), v, now, "MOCK DATA")
                self._published_to = s
                s += 1
            m = h.market
            if m is not None and m.is_mock and m.strike is not None:
                self._markets[m.ticker] = (m.close_ts, m.strike)
            for tk, (close, strike) in list(self._markets.items()):
                if tk in self._settled:
                    self._markets.pop(tk, None)
                elif now >= close + 5:
                    ev = self.settlement_value(close)
                    if ev is not None:
                        self._settled.add(tk)
                        h.on_settlement_result(tk, ev, "yes" if ev >= strike else "no")
