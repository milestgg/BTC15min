"""Kalshi public REST client (market data only, no auth)."""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Optional

import httpx

from backend.core.config import KalshiCfg
from backend.core.models import KalshiMarket, KalshiTrade, PriceLevel
from backend.ingestion.timeutil import fnum, parse_rfc3339

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------- pure parsers
def parse_levels(raw: Any) -> list[PriceLevel]:
    """[["0.0700","4672.99"], ...] (any order) -> [(price, size)] sorted DESC, size>0."""
    out: list[PriceLevel] = []
    for row in raw or []:
        try:
            p, s = float(row[0]), float(row[1])
        except (TypeError, ValueError, IndexError):
            continue
        if s > 0:
            out.append((round(p, 4), s))
    out.sort(key=lambda x: -x[0])
    return out


def parse_orderbook(resp: dict) -> tuple[list[PriceLevel], list[PriceLevel]]:
    """Returns (yes_bids_desc, no_bids_desc) from {"orderbook_fp": {"yes_dollars": [...], "no_dollars": [...]}}."""
    ob = resp.get("orderbook_fp") or resp.get("orderbook") or {}
    yes = ob.get("yes_dollars", ob.get("yes_dollars_fp"))
    no = ob.get("no_dollars", ob.get("no_dollars_fp"))
    return parse_levels(yes), parse_levels(no)


def parse_market(raw: dict, series: Optional[dict] = None, settlement_window_s: int = 60) -> KalshiMarket:
    series = series or {}
    event_ticker = raw.get("event_ticker", "")
    series_ticker = raw.get("series_ticker") or series.get("ticker") or (event_ticker.split("-")[0] if event_ticker else "")
    price_ranges = [{str(k): str(v) for k, v in pr.items()} for pr in (raw.get("price_ranges") or [])]
    return KalshiMarket(
        ticker=raw["ticker"],
        event_ticker=event_ticker,
        series_ticker=series_ticker,
        title=raw.get("title") or raw.get("yes_sub_title") or "",
        open_ts=parse_rfc3339(raw.get("open_time")) or 0.0,
        close_ts=parse_rfc3339(raw.get("close_time")) or 0.0,
        expected_expiration_ts=parse_rfc3339(raw.get("expected_expiration_time")),
        strike=fnum(raw.get("floor_strike")),
        strike_type=raw.get("strike_type", ""),
        status=raw.get("status", ""),
        rules_primary=raw.get("rules_primary", "") or "",
        rules_secondary=raw.get("rules_secondary", "") or "",
        price_ranges=price_ranges,
        fee_type=series.get("fee_type", "quadratic") or "quadratic",
        fee_multiplier=float(fnum(series.get("fee_multiplier"), 1.0) or 1.0),
        settlement_window_s=settlement_window_s,
        is_mock=False,
    )


def parse_trade(raw: dict) -> Optional[KalshiTrade]:
    yp = fnum(raw.get("yes_price_dollars"))
    if yp is None:
        np_ = fnum(raw.get("no_price_dollars"))
        yp = None if np_ is None else round(1.0 - np_, 4)
    ts = parse_rfc3339(raw.get("created_time"))
    if yp is None or ts is None:
        return None
    side = raw.get("taker_outcome_side", "yes")
    return KalshiTrade(
        ts=ts,
        ticker=raw.get("ticker", ""),
        yes_price=yp,
        count=fnum(raw.get("count_fp"), fnum(raw.get("count"), 0.0)) or 0.0,
        taker_outcome_side="no" if side == "no" else "yes",
        trade_id=str(raw.get("trade_id", "")),
    )


# ---------------------------------------------------------------------- client
class KalshiRestClient:
    def __init__(
        self,
        cfg: KalshiCfg,
        timeout: float = 8.0,
        retries: int = 3,
        client: Optional[httpx.AsyncClient] = None,
    ) -> None:
        self.cfg = cfg
        self.retries = retries
        self._client = client or httpx.AsyncClient(
            base_url=cfg.rest_url.rstrip("/"), timeout=httpx.Timeout(timeout, connect=5.0), headers={"Accept": "application/json"}
        )
        self.series: dict = {}

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _get(self, path: str, params: Optional[dict] = None, retries: Optional[int] = None) -> dict:
        last_exc: Optional[Exception] = None
        n_retries = self.retries if retries is None else retries
        for attempt in range(n_retries + 1):
            delay = 0.5 * (2**attempt)
            try:
                r = await self._client.get(path, params=params)
                if r.status_code == 429 or r.status_code >= 500:
                    ra = r.headers.get("Retry-After")
                    if ra:
                        try:
                            delay = max(delay, float(ra))
                        except ValueError:
                            pass
                    last_exc = httpx.HTTPStatusError(f"{r.status_code}", request=r.request, response=r)
                else:
                    r.raise_for_status()
                    return r.json()
            except (httpx.TransportError, httpx.TimeoutException) as e:
                last_exc = e
            if attempt < n_retries:
                log.debug("kalshi GET %s retry %d in %.1fs (%r)", path, attempt + 1, delay, last_exc)
                await asyncio.sleep(delay)
        assert last_exc is not None
        raise last_exc

    async def get_series(self, series_ticker: Optional[str] = None) -> dict:
        d = await self._get(f"/series/{series_ticker or self.cfg.series_ticker}")
        self.series = d.get("series", d)
        return self.series

    async def get_markets(self, series_ticker: Optional[str] = None, status: str = "open", limit: int = 100) -> list[KalshiMarket]:
        d = await self._get(
            "/markets", {"series_ticker": series_ticker or self.cfg.series_ticker, "status": status, "limit": limit}
        )
        out = []
        for raw in d.get("markets", []):
            try:
                out.append(parse_market(raw, self.series, self.cfg.settlement_window_s))
            except (KeyError, TypeError) as e:
                log.warning("skipping malformed market: %r", e)
        return out

    async def get_market(self, ticker: str) -> KalshiMarket:
        d = await self._get(f"/markets/{ticker}")
        return parse_market(d["market"], self.series, self.cfg.settlement_window_s)

    async def get_market_raw(self, ticker: str) -> dict:
        """Raw market object (includes `result` / `expiration_value` once settled)."""
        d = await self._get(f"/markets/{ticker}")
        return d.get("market", d)

    async def get_live_data(self, event_ticker: str) -> dict:
        """Public, no auth: official rolling 60 s BRTI average series for the event (single attempt; the caller backs off)."""
        return await self._get(f"/live_data/events/{event_ticker}", retries=0)

    async def get_orderbook(self, ticker: str, depth: int = 0) -> tuple[list[PriceLevel], list[PriceLevel]]:
        d = await self._get(f"/markets/{ticker}/orderbook", {"depth": depth} if depth else None)
        return parse_orderbook(d)

    async def get_trades(self, ticker: str, min_ts: Optional[float] = None, limit: int = 100) -> list[KalshiTrade]:
        params: dict[str, Any] = {"ticker": ticker, "limit": limit}
        if min_ts is not None:
            params["min_ts"] = int(min_ts)
        d = await self._get("/markets/trades", params)
        out = [t for t in (parse_trade(x) for x in d.get("trades", [])) if t is not None]
        out.sort(key=lambda t: t.ts)
        return out
