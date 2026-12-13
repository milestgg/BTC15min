"""Engine: owns the hub, analysis, pricing, scanner, paper trader and persistence.

PRICE SPACE: every decision runs on the OFFICIAL raw per-second BRTI print (Kalshi WS `cfbenchmarks_value`), exactly the index
Kalshi settles on. Candles, levels, sweeps, structure, FVGs, ATR/RSI/EMA, targets, invalidations, the fair value and the exit
checks all use it with NO basis shift. Coinbase (trades, L2 book, volume) is flow-only and feeds scores/confirmations. When the
official print is missing/stale (> kalshi.official_spot_max_age_s) signals are disabled with "Official BRTI price unavailable";
no Coinbase- or avg60-derived price is ever substituted. Kalshi's rolling avg60 is a settlement cross-check only.

The per-tick pipeline (`Engine.tick`) is synchronous and network-free so the exact same logic runs
in the live asyncio loop (`Engine.run`) and in historical replay (`backend.paper_trading.replay`).
Only the engine/ingestion layers read the clock (through the injected `Clock`).
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import time
from dataclasses import dataclass, fields, replace
from pathlib import Path
from typing import Any, Callable, Optional

import numpy as np
from pydantic import BaseModel, ValidationError

from backend.core.clock import Clock, WallClock
from backend.core.config import ROOT_DIR, Secrets, Settings, _deep_merge
from backend.core.models import (
    AnalysisSnapshot,
    Candle,
    ContractEvaluation,
    ExitAlert,
    FairValue,
    PaperTrade,
    Projection,
    Signal,
    KalshiMarket,
    Trade,
    to_jsonable,
)
from backend.indicators import basic
from backend.ingestion.brti_feed import round2
from backend.ingestion.hub import OFFICIAL_PRICE_UNAVAILABLE, MarketDataHub
from backend.opportunity_scanner.scanner import DIRECTIONS, OpportunityScanner, ScanResult
from backend.opportunity_scanner.targets import atr_for, plan_levels
from backend.opportunity_scanner.exits import check_exits
from backend.paper_trading.metrics import compare_policies, full_metrics
from backend.paper_trading.simulator import PaperTrader
from backend.pricing.execution import contract_quote
from backend.pricing.fair_value import compute_fair_value
from backend.pricing.projection import project_contract, scenario_grid, scenario_value
from backend.pricing.reference import WindowObs, settlement_from_prints, window_observed
from backend.pricing.volatility import EwmaVolEstimator
from backend.reversal_engine.analyzer import Analyzer
from backend.storage.parquet_recorder import RawEventRecorder
from backend.storage.sqlite_store import SqliteStore

log = logging.getLogger(__name__)

CANDLE_MIN_INTERVAL_S = 0.25  # <= 4 forming-candle updates / s / timeframe
CHART_LIMIT_MAX = 5000
RECENT_ALERTS = 50
VOL_WARMUP_REASON = "volatility estimator warming up"
HISTORY_LOOKBACK_CAP_S = 24 * 3600  # how far back the BRTI candle backfill reads recorded official prints


class ConfigError(Exception):
    """Raised by apply_config; `.errors` is a pydantic-style error list."""

    def __init__(self, errors: list[dict]) -> None:
        super().__init__("invalid configuration")
        self.errors = errors


class NotReady(Exception):
    pass


@dataclass
class TickCtx:
    """Everything a tick computed (kept for state building / tests)."""

    now: float
    proxy: Optional[float] = None  # Coinbase mid: FLOW only, never used as a price for decisions
    ref: Optional[float] = None  # official BRTI spot used for pricing (None unless fresh)
    strike_proxy: Optional[float] = None  # == strike (kept for the API); there is no proxy space any more
    data_ok: bool = False
    reasons: Optional[list[str]] = None
    analysis: Optional[AnalysisSnapshot] = None
    fv: Optional[FairValue] = None
    scan: Optional[ScanResult] = None
    projections: Optional[dict[str, Projection]] = None
    grid: Optional[dict] = None
    market: Optional[KalshiMarket] = None
    brti: Optional[float] = None  # official raw BRTI print (fresh), else None
    brti_official: bool = False
    analysis_price: Optional[float] = None  # price the analyzer ran on (last official print, fresh or not)
    obs: Optional[WindowObs] = None
    warnings: Optional[list[str]] = None
    duration_ms: float = 0.0


# --------------------------------------------------------------------------- config helpers
def _unknown_keys(model_cls: type[BaseModel], d: dict, path: tuple = ()) -> list[dict]:
    errs: list[dict] = []
    for k, v in d.items():
        field = model_cls.model_fields.get(k)
        if field is None:
            errs.append({"loc": list(path + (k,)), "msg": "unknown setting", "type": "extra_forbidden"})
            continue
        ann = field.annotation
        if isinstance(v, dict) and isinstance(ann, type) and issubclass(ann, BaseModel):
            errs.extend(_unknown_keys(ann, v, path + (k,)))
    return errs


class Engine:
    def __init__(
        self,
        settings: Settings,
        secrets: Optional[Secrets] = None,
        clock: Optional[Clock] = None,
        store: Optional[SqliteStore] = None,
        recorder: Optional[RawEventRecorder] = None,
        hub: Optional[MarketDataHub] = None,
        *,
        build_state: bool = True,
        publish: bool = True,
    ) -> None:
        self.settings = settings
        self.clock: Clock = clock or WallClock()
        self.store = store
        self.recorder = recorder
        self.build_state = build_state
        self.publish_enabled = publish
        self.hub = hub or MarketDataHub(settings, secrets, self.clock)
        self.analyzer = Analyzer(settings)
        self.vol = EwmaVolEstimator.from_cfg(settings.pricing, long=False)
        self.history_root: Optional[Path] = None  # recorded official prints to backfill the BRTI candles at start (read-only)
        self.scanner = OpportunityScanner(settings)
        self.paper = PaperTrader(settings, self._on_paper_update)
        self._config_hash = settings.config_hash()
        self.warmup_until = 0.0  # replay: treat data as not-ok before this time

        # in-memory logs (always kept; the store, when present, is the durable copy)
        self.signals: dict[str, Signal] = {}
        self.exit_alerts: list[ExitAlert] = []
        self.hold_events: list[ExitAlert] = []  # hold_start / hold_end (in-memory only)
        self.recent_alerts: list[ExitAlert] = []
        self.signals_total = 0
        self.no_trade_log: list[dict] = []

        # tick state
        self._last_vol_ts: float = 0.0
        self._calibrated: Optional[tuple[str, Optional[float]]] = None
        self._known_markets: dict[str, KalshiMarket] = {}
        self._settle_est: dict[str, float] = {}
        self._latest_settle: Optional[float] = None
        self._latest_settle_src = "estimated settlement"
        self._settle_src: dict[str, str] = {}  # ticker -> "expiration_value" | "official raw prints" | "official avg60"
        self._reconciled: set[str] = set()
        self._cand_state: dict[tuple[str, int], dict] = {}
        self.last_ctx: Optional[TickCtx] = None
        self.latest_state: Optional[dict] = None
        self._last_state_push = 0.0
        self._last_candle_push: dict[int, float] = {}
        self._last_forming_start: dict[int, int] = {}
        self._last_closed_start: dict[int, int] = {}
        self._metrics_cache: Optional[dict] = None
        self._metrics_ts = -1e9
        self._metrics_dirty = True
        self._tick_count = 0
        self._overruns = 0
        self._last_overrun_log = 0.0
        self._last_error_log = 0.0
        self.error_count = 0

        # broadcaster
        self._subs: set[asyncio.Queue] = set()
        self._loop_task: Optional[asyncio.Task] = None
        self._stopping = False
        self.hub.add_market_listener(self._on_market_change)

    # ------------------------------------------------------------------ construction
    @classmethod
    def create(cls, settings: Settings, secrets: Optional[Secrets] = None, clock: Optional[Clock] = None) -> "Engine":
        """Production wiring: SQLite store, config overrides, raw-event recorder."""
        store = SqliteStore(str(sqlite_path_for(settings)))
        try:
            overrides = store.get_config_overrides()
        except Exception:  # noqa: BLE001
            log.exception("could not read config overrides")
            overrides = {}
        if overrides:
            try:
                settings = settings.merged(overrides)
                log.info("applied persisted config overrides (%d top-level keys)", len(overrides))
            except ValidationError:
                log.exception("persisted config overrides are invalid; ignoring")
        recorder = None
        if settings.app.record_raw_events:
            sub = "raw_mock" if settings.app.data_mode == "mock" else "raw"
            recorder = RawEventRecorder(str(_data_path(settings, sub)))
        eng = cls(settings, secrets, clock, store=store, recorder=recorder)
        if recorder is not None:
            eng.hub.add_event_listener(recorder.as_listener())
        if settings.app.data_mode == "live":
            eng.history_root = _data_path(settings, "raw")  # read-only: official prints recorded earlier
        eng._load_history()
        return eng

    def _load_history(self) -> None:
        if self.store is None:
            return
        try:
            for s in reversed(self.store.list_signals(limit=500)):
                self.signals[s.id] = s
            self.signals_total = len(self.store.list_signals(limit=1_000_000))
            self.exit_alerts = list(reversed(self.store.list_exit_alerts(limit=500)))
            self.recent_alerts = self.exit_alerts[-RECENT_ALERTS:]
        except Exception:  # noqa: BLE001
            log.exception("could not load history from the store")

    # ------------------------------------------------------------------ lifecycle
    async def start(self) -> None:
        if self.history_root is not None:
            self.backfill_official_history(self.history_root, self.clock.now())
        await self.hub.start()
        self.prime_from_candles()
        self._stopping = False
        self._loop_task = asyncio.create_task(self.run(), name="engine_loop")
        log.info("engine started (mode=%s tick=%dms)", self.hub.mode, self.settings.app.engine_tick_ms)

    async def stop(self) -> None:
        self._stopping = True
        if self._loop_task is not None:
            self._loop_task.cancel()
            try:
                await self._loop_task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
            self._loop_task = None
        await self.hub.stop()
        if self.recorder is not None:
            try:
                self.recorder.close()
            except Exception:  # noqa: BLE001
                log.exception("recorder close failed")
        if self.store is not None:
            try:
                self.store.close()
            except Exception:  # noqa: BLE001
                log.exception("store close failed")
        log.info("engine stopped")

    def backfill_official_history(self, root: Path | str, now: float, lookback_s: Optional[float] = None) -> int:
        """Rebuild the BRTI candle history (and the in-window prints) from OFFICIAL raw prints recorded earlier in `root`
        (data/raw `brti_spot` events; read-only; events flagged `mock` are skipped). Periods without recorded prints stay gaps:
        nothing is shifted or filled from Coinbase. Returns the number of prints loaded."""
        from backend.storage.parquet_recorder import iter_raw_events

        cs = self.settings.candles
        want = max((cs.max_history.get(i, 1000) * i for i in cs.intervals), default=3600)
        span = float(min(lookback_s if lookback_s is not None else want, HISTORY_LOOKBACK_CAP_S))
        seen: dict[float, float] = {}
        try:
            for _ts, kind, payload in iter_raw_events(str(root), now - span, now + 5.0, kinds=("brti_spot",)):
                if kind != "brti_spot" or payload.get("mock"):
                    continue
                try:
                    seen[float(payload["t"])] = float(payload["value"])
                except (KeyError, TypeError, ValueError):
                    continue
        except Exception:  # noqa: BLE001
            log.exception("BRTI history backfill failed; the candles start empty")
            return 0
        n = self.hub.load_official_history(sorted(seen.items()))
        if n:
            log.info("backfilled %d official BRTI prints (%.0f s span) from %s", n, (self.hub.brti_history_to or 0) - (self.hub.brti_history_from or 0), root)
        return n

    def _consume_prints(self) -> None:
        """Feed every official raw print not yet seen to the volatility estimator (priming at start, one per second live)."""
        for ts, v in self.hub.brti_spot:
            if ts > self._last_vol_ts:
                self.vol.update(ts, v)
                self._last_vol_ts = ts

    def prime_from_candles(self) -> None:
        """Warm the vol estimator from the official prints already held (backfill / mock prefill)."""
        self._consume_prints()
        if self.hub.brti_spot:
            log.info("primed volatility from %d official BRTI prints", len(self.hub.brti_spot))

    async def run(self) -> None:
        tick_s = self.settings.app.engine_tick_ms / 1000.0
        loop = asyncio.get_running_loop()
        nxt = loop.time()
        while not self._stopping:
            tick_s = self.settings.app.engine_tick_ms / 1000.0
            self.tick(self.clock.now())
            nxt += tick_s
            delay = nxt - loop.time()
            if delay < 0:  # overran: do not try to catch up
                nxt = loop.time()
                delay = 0.0
            await asyncio.sleep(delay)

    # ------------------------------------------------------------------ broadcaster
    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=500)
        self._subs.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self._subs.discard(q)

    def _publish(self, typ: str, data: Any, **extra: Any) -> None:
        if not self.publish_enabled or not self._subs:
            return
        msg = {"type": typ, **extra, "data": data}
        try:
            text = json.dumps(msg, separators=(",", ":"), allow_nan=False)
        except ValueError:
            text = json.dumps(to_jsonable(msg), separators=(",", ":"))
        for q in list(self._subs):
            try:
                q.put_nowait(text)
            except asyncio.QueueFull:
                try:
                    q.get_nowait()  # drop oldest
                    q.put_nowait(text)
                except Exception:  # noqa: BLE001
                    pass

    # ------------------------------------------------------------------ callbacks
    def _on_paper_update(self, t: PaperTrade) -> None:
        self._metrics_dirty = True
        if self.store is not None:
            try:
                self.store.save_paper_trade(t)
            except Exception:  # noqa: BLE001
                log.exception("save_paper_trade failed")
        self._publish("paper_trade", to_jsonable(t))

    def _on_market_change(self, old: Optional[KalshiMarket], new: KalshiMarket) -> None:
        """Hub market listener: settle estimate for the old market, expire old signals."""
        try:
            if old is not None:
                self._known_markets.setdefault(old.ticker, old)
                self._compute_settle_estimate(old)
            self._known_markets[new.ticker] = new
            self._calibrated = (new.ticker, new.strike)
            self.scanner.on_market_change(new)
            log.info("market change -> %s strike=%s", new.ticker, new.strike)
            if len(self._known_markets) > 6:
                for k in sorted(self._known_markets, key=lambda k: self._known_markets[k].close_ts)[:-6]:
                    self._known_markets.pop(k, None)
        except Exception:  # noqa: BLE001
            log.exception("market-change handling failed")

    def _pricing_market(self, m: KalshiMarket) -> KalshiMarket:
        """Market whose `close_ts` is the time of the LAST averaged BRTI sample (close - 1 s for Kalshi): the pricing
        functions model 60 samples at close-59 .. close."""
        off = self.settings.pricing.settle_sample_offset_s
        return replace(m, close_ts=m.close_ts - off) if off else m

    def official_settlement(self, m: KalshiMarket) -> Optional[tuple[float, str]]:
        """(value, source) of the settlement value, if known. Kalshi's `expiration_value` is final. Otherwise the average of the
        60 official raw per-second prints before close (the rule Kalshi defines), rounded to 2 dp. Only when too few raw prints
        were seen is Kalshi's published rolling avg60 at close-1 s used (settlement verification of last resort, never a
        decision input)."""
        res = self.hub.settlements.get(m.ticker)
        if res and res.get("expiration_value") is not None:
            return float(res["expiration_value"]), "expiration_value"
        off = self.settings.pricing.settle_sample_offset_s
        v = settlement_from_prints(m, self.hub.spot_by_sec, off, self.settings.pricing.window_min_coverage)
        if v is not None:
            return round2(v), "official raw prints"
        a = self.hub.avg60_by_sec.get(int(math.ceil(m.close_ts)) - int(round(off)))
        if a is not None:
            return round2(a), "official avg60"
        return None

    def _compute_settle_estimate(self, m: KalshiMarket) -> Optional[float]:
        """Settlement value of an expired market, cached per ticker and upgraded to Kalshi's expiration_value when it arrives."""
        off = self.official_settlement(m)
        if off is not None:
            self._settle_est[m.ticker], self._settle_src[m.ticker] = off
            if len(self._settle_est) > 20:
                k = next(iter(self._settle_est))
                self._settle_est.pop(k)
                self._settle_src.pop(k, None)
            return off[0]
        return self._settle_est.get(m.ticker)

    # ------------------------------------------------------------------ price helpers
    def proxy_price(self) -> Optional[float]:
        """Coinbase book mid (else last trade). FLOW ONLY: used to map book walls and for display, never a decision price."""
        b = self.hub.btc_book
        if b is not None and b.valid:
            m = b.mid
            if m is not None and math.isfinite(m) and m > 0:
                return float(m)
        return self.hub.last_price

    def official_now(self, now: float) -> Optional[float]:
        """The live official BRTI print, only while fresh (<= kalshi.official_spot_max_age_s); else None."""
        sp = self.hub.official_spot(now)
        return None if sp is None else sp[1]

    def _pricing_settings(self, now: float) -> Settings:
        """Settings copy for the pricing functions: official prints are exact, so the legacy basis uncertainty is the
        configured `pricing.official_extra_sd` (0 by default)."""
        pr = self.settings.pricing.model_copy(update={"basis_known_sd": self.settings.pricing.official_extra_sd})
        return self.settings.model_copy(update={"pricing": pr})

    def _reconcile_settlements(self) -> None:
        """Kalshi's official market result arrived: cross-check it against our raw-print average and Kalshi's avg60, fix paper trades."""
        for tk, res in list(self.hub.settlements.items()):
            if tk in self._reconciled:
                continue
            self._reconciled.add(tk)
            ev, result = res.get("expiration_value"), res.get("result") or ""
            m = self._known_markets.get(tk)
            if m is not None and ev is not None:
                off = self.settings.pricing.settle_sample_offset_s
                mine = settlement_from_prints(m, self.hub.spot_by_sec, off, self.settings.pricing.window_min_coverage)
                a = self.hub.avg60_by_sec.get(int(math.ceil(m.close_ts)) - int(round(off)))
                bad = []
                if mine is not None and abs(round2(mine) - ev) > 0.005:
                    bad.append(f"raw-print average {mine:.4f}")
                if a is not None and abs(round2(a) - ev) > 0.005:
                    bad.append(f"avg60 {a:.4f}")
                if bad:
                    log.warning("settlement mismatch %s: expiration_value %.2f vs %s", tk, ev, "; ".join(bad))
                else:
                    log.info("settlement confirmed %s: expiration_value=%s result=%s (raw-print avg %s)", tk, ev, result,
                             "n/a" if mine is None else f"{mine:.4f}")
            self.paper.reconcile(tk, str(result).lower(), ev)
        if len(self._reconciled) > 100:
            self._reconciled = set(list(self._reconciled)[-50:])

    # ------------------------------------------------------------------ THE tick
    def tick(self, now: Optional[float] = None, raise_errors: bool = False) -> Optional[TickCtx]:
        """One engine step. Never raises (unless raise_errors) so the loop survives any bug."""
        now = self.clock.now() if now is None else now
        t0 = time.perf_counter()
        try:
            ctx = self._tick(now)
        except Exception:  # noqa: BLE001
            self.error_count += 1
            if raise_errors:
                raise
            wall = time.monotonic()
            if wall - self._last_error_log > 5.0:
                self._last_error_log = wall
                log.exception("engine tick failed (errors so far: %d)", self.error_count)
            return None
        dur = (time.perf_counter() - t0) * 1000.0
        ctx.duration_ms = dur
        budget = float(self.settings.app.engine_tick_ms)
        if dur > budget:
            self._overruns += 1
            wall = time.monotonic()
            if wall - self._last_overrun_log > 10.0:
                self._last_overrun_log = wall
                log.warning("engine tick took %.0f ms (budget %.0f ms); %d overruns so far", dur, budget, self._overruns)
        self.last_ctx = ctx
        return ctx

    def _tick(self, now: float) -> TickCtx:
        hub, st = self.hub, self.settings
        ctx = TickCtx(now=now)
        self._tick_count += 1
        hub.candles.on_time(now)  # Coinbase candles: volume / flow only
        hub.brti_candles.on_time(now)  # official BRTI candles (built from the raw prints as they arrive)
        hub.tick(now)

        # THE price: the live official raw BRTI print (None unless fresh). Coinbase mid is flow-only (wall mapping / display).
        cb_mid = self.proxy_price()
        ctx.proxy = cb_mid
        spot = self.official_now(now)
        ctx.brti, ctx.brti_official, ctx.ref = spot, spot is not None, spot
        self._consume_prints()
        latest = hub.latest_spot()
        analysis_price = spot if spot is not None else (latest[1] if latest is not None else None)  # stale print: analysis only, signals off
        ctx.analysis_price = analysis_price

        market = hub.market
        ctx.market = market
        if market is not None:
            self._known_markets[market.ticker] = market
            # strike may arrive/change without a ticker change (listeners fire on ticker change only)
            if self._calibrated != (market.ticker, market.strike):
                self._calibrated = (market.ticker, market.strike)
                self.scanner.on_market_change(market)
        for m in list(self._known_markets.values()):
            if now >= m.close_ts and self._settle_src.get(m.ticker) != "expiration_value":
                self._compute_settle_estimate(m)
        expired = [m for m in self._known_markets.values() if now >= m.close_ts and m.ticker in self._settle_est]
        self._latest_settle, self._latest_settle_src = None, "estimated settlement"
        if expired:
            lm = max(expired, key=lambda m: m.close_ts)
            src = self._settle_src.get(lm.ticker, "estimate")
            if src == "expiration_value" or now >= lm.close_ts + st.pricing.official_settle_wait_s:
                self._latest_settle, self._latest_settle_src = self._settle_est[lm.ticker], f"official settlement ({src})"

        data_ok, reasons = hub.data_ok(now)  # includes "Official BRTI price unavailable" when the raw print is missing/stale
        reasons = list(reasons)
        warnings: list[str] = []
        if hub.brti_source(now) == "kalshi_live_data_avg60":
            warnings.append("only Kalshi's rolling avg60 is alive: it is a cross-check and is never used for decisions")
        strike = market.strike if market is not None else None
        ctx.strike_proxy = strike
        pm = self._pricing_market(market) if market is not None else None
        obs: Optional[WindowObs] = None
        if market is not None and strike is not None and pm is not None and now < market.close_ts:
            obs = window_observed(pm, now, hub.spot_by_sec)
            cov = obs.coverage
            if obs.n_expected >= 5 and cov is not None and cov < st.pricing.window_min_coverage:
                data_ok = False
                reasons.append(f"settlement window: only {obs.n_official}/{obs.n_expected} official BRTI prints seen")
        ctx.warnings = warnings
        if now < self.warmup_until:
            data_ok = False
            reasons.append("replay warm-up")
        sigma = self.vol.sigma_per_sec()
        if sigma is None:
            data_ok = False
            reasons.append(VOL_WARMUP_REASON)
        ctx.data_ok, ctx.reasons = data_ok, reasons

        # --- analysis: BRTI candles + official price (price levels); Coinbase only for flow (trades, book, volume)
        if analysis_price is not None:
            candles_by_tf = {tf: hub.brti_candles.get(tf, None, True) for tf in st.candles.intervals}
            flow_candles = {tf: hub.candles.get(tf, None, True) for tf in st.candles.intervals}
            wall_offset = (spot - cb_mid) if (spot is not None and cb_mid is not None) else None
            ctx.analysis = self.analyzer.run(
                candles_by_tf, list(hub.recent_trades), hub.btc_book, analysis_price, now, data_ok, reasons, strike,
                flow_candles, wall_offset,
            )

        # --- pricing (official BRTI space; `pm.close_ts` = time of the last averaged sample)
        observed: list[float] = []
        priced = (
            market is not None and strike is not None and spot is not None and sigma is not None and pm is not None
            and now < market.close_ts
        )
        projections: dict[str, Projection] = {}
        if priced:
            assert market is not None and strike is not None and spot is not None and sigma is not None and pm is not None
            pst = self._pricing_settings(now)
            ref = spot
            ctx.obs = obs
            observed = obs.values if obs is not None else []
            w = int(market.settlement_window_s or 60)
            ctx.fv = compute_fair_value(ref, strike, now, pm.close_ts, sigma, observed, pst.pricing, 0.0, True, w)
            ctx.fv.tau_s = market.tau(now)  # report time to the real close (pricing used close - 1 s)
            if ctx.analysis is not None:
                for d in DIRECTIONS:
                    quote = contract_quote(hub.kalshi_book, d, st.scanner.depth_ticks, now, market.price_ranges)
                    target, src, inv = plan_levels(d, ctx.analysis, st)
                    projections[d] = project_contract(
                        d, ref, strike, now, pm.close_ts, sigma, observed, target, src, inv, quote, pst,
                        0.0, True, w, market.price_ranges,
                    )
                ctx.grid = self._grid(ctx.analysis, ref, strike, now, pm, sigma, observed)
        ctx.projections = projections

        # --- scanner -> paper
        if market is not None and ctx.analysis is not None:
            scan = self.scanner.step(
                now, ctx.analysis, ctx.fv, hub.kalshi_book, market, projections, data_ok, reasons, self._config_hash
            )
            ctx.scan = scan
            self._handle_scan(scan, now)
            # signals already exited by a profit alert still have open policy paper trades: keep the defensive exits live
            shadow_hold: list[ExitAlert] = []
            for sig in self.paper.shadow_signals():
                q = contract_quote(hub.kalshi_book, sig.direction, st.scanner.depth_ticks, now, market.price_ranges)
                a = check_exits(sig, now, ctx.analysis, ctx.fv, q, market, st, data_ok, defensive_only=True, hold_events=shadow_hold)
                if a is not None:
                    log.info("PAPER defensive exit for shadowed signal %s: %s", sig.id[:8], a.reason)
                    self.paper.on_exit_alert(a, now)
            self._record_hold_events(shadow_hold)
        self._reconcile_settlements()
        self.paper.on_tick(now, hub.kalshi_book, market, self._latest_settle, self._latest_settle_src, ctx.fv)

        # --- outputs
        if self.build_state:
            self.latest_state = self._build_state(ctx)
            if self._subs and (now - self._last_state_push) * 1000.0 >= st.app.state_push_interval_ms - 1:
                self._last_state_push = now
                self._publish("state", self.latest_state)
            self._publish_candles(now)
        return ctx

    # ------------------------------------------------------------------ scanner output handling
    def _record_hold_events(self, events: list[ExitAlert]) -> None:
        """hold_start / hold_end: informational, never an exit and never sent to the paper trader."""
        for h in events:
            self.hold_events.append(h)
            self.hold_events = self.hold_events[-RECENT_ALERTS:]
            self._publish("hold_event", to_jsonable(h))
            log.info("HOLD %s: %s", h.reason, h.detail)

    def _handle_scan(self, scan: ScanResult, now: float) -> None:
        for s in scan.new_signals:
            s.basis = 0.0  # signals are in official BRTI space already
            s.btc_price_brti = s.btc_price
            s.btc_target_brti = s.btc_target
            s.btc_invalidation_brti = s.btc_invalidation
            self.signals[s.id] = s
            self.signals_total += 1
            if self.store is not None:
                self._safe(self.store.save_signal, s)
            self.paper.on_signal(s, now)
            self._publish("signal", to_jsonable(s))
            log.info(
                "SIGNAL %s %s %s opp=%.0f rev=%.0f ask=%.3f fair=%.3f", s.direction, s.setup_type, s.ticker,
                s.opportunity_score, s.reversal_score, s.entry_ask, s.fair_value,
            )
        for a in scan.exit_alerts:
            self.exit_alerts.append(a)
            self.recent_alerts.append(a)
            self.recent_alerts = self.recent_alerts[-RECENT_ALERTS:]
            if self.store is not None:
                self._safe(self.store.save_exit_alert, a)
            self.paper.on_exit_alert(a, now)
            self._publish("exit_alert", to_jsonable(a))
            log.info("EXIT ALERT %s: %s", a.reason, a.detail)
        self._record_hold_events(scan.hold_events)
        for s in scan.updated_signals:
            self.signals[s.id] = s
            if self.store is not None:
                self._safe(self.store.update_signal, s)
            self._publish("signal", to_jsonable(s))
        if len(self.signals) > 2000:
            for k in list(self.signals)[:500]:
                self.signals.pop(k, None)

    @staticmethod
    def _safe(fn: Callable, *a: Any) -> None:
        try:
            fn(*a)
        except Exception:  # noqa: BLE001
            log.exception("persistence call %s failed", getattr(fn, "__name__", fn))

    # ------------------------------------------------------------------ scenario grid
    def _grid(
        self, analysis: AnalysisSnapshot, spot: float, strike: float,
        now: float, market: KalshiMarket, sigma: float, observed: list[float],
    ) -> dict:
        """Scenario grid in official BRTI prices around the live print (+ the strike row)."""
        pj = self.settings.projection
        atr = atr_for(analysis, self.settings)
        step = max(pj.scenario_step_atr * atr, 0.01)
        prices = [round(spot + i * step, 2) for i in range(-pj.scenario_price_steps, pj.scenario_price_steps + 1)]
        sp = round(strike, 2)
        if sp not in prices:
            prices.append(sp)
        prices = sorted(set(prices))
        return scenario_grid(
            spot, strike, now, market.close_ts, sigma, observed, prices, list(pj.horizons_s), self._pricing_settings(now),
            0.0, True, int(market.settlement_window_s or 60),
        )

    # ------------------------------------------------------------------ state snapshot
    def _paper_metrics(self, now: float) -> dict:
        if self._metrics_cache is None or (self._metrics_dirty and now - self._metrics_ts >= 1.0) or now - self._metrics_ts > 15.0:
            self._metrics_cache = self.metrics()
            self._metrics_ts = now
            self._metrics_dirty = False
        return self._metrics_cache

    def _hold_status(self) -> dict:
        """Current hold-to-settlement status per active signal and per open paper trade."""
        sigs = {s.id: {"holding": True, "since": s.hold_since, "confidence": s.hold_confidence}
                for s in self.scanner.active_signals() if s.hold_active}
        trades = {t.id: {"holding": True, "since": t.hold_entered_ts, "confidence": t.hold_confidence, "policy": t.policy}
                  for t in self.paper.open_trades() if t.held_to_settle}
        return {"enabled": self.settings.exits.hold_to_settle_enabled, "signals": sigs, "trades": trades}

    def _build_state(self, ctx: TickCtx) -> dict:
        hub, now = self.hub, ctx.now
        b = hub.btc_book
        proxy = ctx.proxy
        analysis = ctx.analysis
        scan = ctx.scan
        market = ctx.market
        ind60 = analysis.indicators.get(60) if analysis else None
        sigma = self.vol.sigma_per_sec()
        reasons = list(ctx.reasons or [])
        enabled = bool(ctx.data_ok and ctx.fv is not None and market is not None)
        if not enabled and not reasons:
            reasons = ["no fair value available"]
        warnings = list(ctx.warnings or [])
        market_json = None
        last_settlement = None
        if market is not None:
            market_json = to_jsonable(market)
            market_json["tau_s"] = market.tau(now)
            obs = ctx.obs
            in_win = obs is not None and obs.n_official > 0
            market_json["settlement_avg_so_far"] = obs.avg_so_far if in_win else None  # official raw prints seen in the window
            market_json["settlement_avg_so_far_n"] = obs.n_official if in_win else 0
            market_json["settlement_window_prints_expected"] = obs.n_expected if obs is not None else 0
            market_json["settlement_projected"] = ctx.fv.mean_settlement if ctx.fv is not None else None
            sett = self.official_settlement(market) if now >= market.close_ts else None
            market_json["settlement_official"] = sett[0] if sett else None
            market_json["settlement_official_source"] = sett[1] if sett else None
            res = hub.settlements.get(market.ticker)
            market_json["settlement_result"] = res.get("result") if res else None
        expired = [m for m in self._known_markets.values() if now >= m.close_ts]
        if expired:
            lm = max(expired, key=lambda m: m.close_ts)
            sett = self.official_settlement(lm)
            val = sett[0] if sett else self._settle_est.get(lm.ticker)
            res = hub.settlements.get(lm.ticker) or {}
            last_settlement = {
                "ticker": lm.ticker, "close_ts": lm.close_ts, "strike": lm.strike, "value": val,
                "source": sett[1] if sett else ("estimate" if val is not None else None), "official": sett is not None,
                "result_calc": (None if val is None or lm.strike is None else ("yes" if val >= lm.strike else "no")),
                "result_kalshi": res.get("result") or None,
            }
        latest_avg = hub.latest_avg60()
        latest_sp = hub.latest_spot()
        brti_src = hub.brti_source(now)
        price_source = "brti_official" if ctx.brti_official else "unavailable"
        sp_age = (now - hub.brti_spot_recv) if hub.brti_spot_recv is not None else None
        analysis_json = None
        if analysis is not None:
            analysis_json = {}
            skip = {"ts", "price", "regime", "indicators"}
            for f in fields(analysis):
                if f.name in skip:
                    continue
                analysis_json[f.name] = to_jsonable(getattr(analysis, f.name))
            analysis_json["orderflow"].pop("book_top", None)
        evals = scan.evaluations if scan is not None else {}
        projs = ctx.projections or {}
        no_trade_reasons = list(scan.no_trade_reasons) if scan is not None else list(reasons)
        no_trade_active = not any(e.qualifies for e in evals.values()) and not (scan is not None and scan.active_signals)
        return {
            "ts": now,
            "mode": hub.mode,
            "btc": {
                # THE price: the live official raw BRTI print (null when missing/stale: signals are then disabled)
                "price": ctx.brti,
                "price_source": price_source,
                "official_available": ctx.brti_official,
                "official_unavailable_reason": None if ctx.brti_official else OFFICIAL_PRICE_UNAVAILABLE,
                "brti_spot": ctx.brti,
                "brti_spot_official": ctx.brti_official,
                "brti_spot_ts": latest_sp[0] if latest_sp else None,
                "brti_spot_age_s": sp_age,
                "brti_source": brti_src,
                # Kalshi's rolling 60 s average: settlement cross-check only, never a decision input
                "brti_avg60": latest_avg[1] if latest_avg else None,
                "brti_avg60_ts": latest_avg[0] if latest_avg else None,
                "brti_avg60_age_s": (now - latest_avg[0]) if latest_avg else None,
                "brti_mock": hub.mode == "mock",
                # Coinbase: flow only (trades / L2 book / volume); never a price for decisions
                "coinbase_price": proxy,
                "bid": b.best_bid if b is not None else hub.ticker_bid,
                "ask": b.best_ask if b is not None else hub.ticker_ask,
                "mid": b.mid if b is not None else None,
                # legacy fields: there is no basis any more (analysis runs on the official BRTI itself)
                "ref_price": ctx.ref,
                "basis": 0.0,
                "basis_known": True,
                "basis_source": "none",
                "basis_age_s": None,
                "basis_sd": 0.0,
                "strike_proxy": ctx.strike_proxy,
                "ts": hub.last_trade_ts,
            },
            "market": market_json,
            "health": [to_jsonable(h) for h in hub.health.values()],
            "signals_enabled": enabled,
            "disabled_reasons": [] if enabled else reasons,
            "warnings": warnings,
            "last_settlement": last_settlement,
            "regime": analysis.regime if analysis else "unknown",
            "volatility": {
                "sigma_per_sec": sigma,
                "annualized": self.vol.annualized(),
                "atr_60": ind60.atr if ind60 is not None else None,
            },
            "indicators": to_jsonable(analysis.indicators) if analysis else {},
            "analysis": analysis_json,
            "fair_value": to_jsonable(ctx.fv) if ctx.fv is not None else None,
            "contracts": {d: (self._brti_eval(evals[d], 0.0) if d in evals else None) for d in DIRECTIONS},
            "projections": {d: (self._brti_projection(projs[d], 0.0) if d in projs else None) for d in DIRECTIONS},
            "scenario_grid": ctx.grid,
            "no_trade": {"active": no_trade_active, "reasons": no_trade_reasons if no_trade_active else []},
            "active_signals": to_jsonable(self.scanner.active_signals()),
            "hold": self._hold_status(),
            "recent_hold_events": to_jsonable(list(reversed(self.hold_events[-10:]))),
            "recent_exit_alerts": to_jsonable(list(reversed(self.recent_alerts[-10:]))),
            "paper": {"open_trades": to_jsonable(self.paper.open_trades()), "metrics": self._paper_metrics(now)},
        }

    @staticmethod
    def _brti_eval(ev: ContractEvaluation, b: float) -> dict:
        """Contract evaluation with BTC levels shifted from proxy (Coinbase) space to BRTI terms."""
        d = to_jsonable(ev)
        for k in ("btc_target", "btc_invalidation"):
            if d.get(k) is not None:
                d[k] = d[k] + b
        d["basis"] = b
        return d

    @staticmethod
    def _brti_projection(pj: Projection, b: float) -> dict:
        d = to_jsonable(pj)
        for k in ("btc_target", "btc_invalidation"):
            if d.get(k) is not None:
                d[k] = d[k] + b
        for pt in d.get("points", []):
            pt["btc_price"] = pt["btc_price"] + b
        d["basis"] = b
        return d

    def _initial_state(self) -> dict:
        ctx = TickCtx(now=self.clock.now(), proxy=self.proxy_price(), market=self.hub.market, reasons=["engine starting"])
        return self._build_state(ctx)

    # ------------------------------------------------------------------ candle streaming
    def _publish_candles(self, now: float) -> None:
        if not self._subs:
            return
        for source, agg in (("coinbase", self.hub.candles), ("brti", self.hub.brti_candles)):
            for tf in self.settings.candles.intervals:
                st = self._cand_state.setdefault((source, tf), {})
                last_start = st.get("forming")
                forming = agg.forming(tf)
                if forming is None:
                    continue
                if last_start is not None and forming.start != last_start:  # closed candles since the last tick
                    prev_closed = st.get("closed", last_start - 1)
                    for c in agg.get(tf, 6, include_forming=False):
                        if c.start > prev_closed:
                            self._publish("candle", to_jsonable(c), tf=tf, source=source)
                            st["closed"] = c.start
                st["forming"] = forming.start
                if now - st.get("push", 0.0) >= CANDLE_MIN_INTERVAL_S:
                    st["push"] = now
                    self._publish("candle", to_jsonable(forming), tf=tf, source=source)

    # ------------------------------------------------------------------ API-facing methods
    def state(self) -> dict:
        if self.latest_state is None:
            self.latest_state = self._initial_state()
        return self.latest_state

    def health(self) -> dict:
        s = self.state()
        feeds = s["health"]
        bad = [f for f in feeds if f.get("stale") or not f.get("connected")]
        return {
            "status": "ok" if not bad and s["signals_enabled"] else "degraded",
            "mode": self.hub.mode,
            "ts": self.clock.now(),
            "signals_enabled": s["signals_enabled"],
            "disabled_reasons": s["disabled_reasons"],
            "feeds": feeds,
            "tick_count": self._tick_count,
            "tick_errors": self.error_count,
            "tick_overruns": self._overruns,
        }

    def candles(self, tf: int, limit: int = 500, source: str = "brti") -> dict:
        """Candles + overlays. source="brti" (default): candles built ONLY from official raw per-second BRTI prints (live prints plus the
        official prints recorded earlier in data/raw; periods without prints are gaps, nothing is shifted or filled from Coinbase).
        source="coinbase": Coinbase exchange candles (volume/flow reference only, NOT used for settlement or any decision)."""
        if tf not in self.settings.candles.intervals:
            raise ValueError(f"unsupported timeframe {tf}; choose from {self.settings.candles.intervals}")
        if source not in ("brti", "coinbase"):
            raise ValueError("source must be 'brti' or 'coinbase'")
        limit = max(1, min(int(limit), CHART_LIMIT_MAX))
        warm = 120  # extra bars so EMAs are settled at the left edge of the window
        meta: dict[str, Any] = {"source": source}
        if source == "brti":
            cs: list[Candle] = self.hub.brti_candles.get(tf, limit + warm, include_forming=True)
            now = self.clock.now()
            meta["price_source"] = "official_raw" if self.hub.brti_spot_fresh(now) else "unavailable"
            meta["label"] = "Official BRTI (Kalshi cfbenchmarks_value raw prints)"
            if self.hub.brti_history_from is not None:
                meta["backfilled_from"] = self.hub.brti_history_from
                meta["backfilled_to"] = self.hub.brti_history_to
        else:
            cs = self.hub.candles.get(tf, limit + warm, include_forming=True)
            meta["label"] = "Coinbase (not used for settlement)"
        overlays: dict[str, list[dict]] = {"vwap": [], "ema9": [], "ema21": []}
        if cs:
            closes = np.array([c.close for c in cs], dtype=float)
            ic = self.settings.indicators
            e9, e21 = basic.ema(closes, ic.ema_fast), basic.ema(closes, ic.ema_slow)
            vw = basic.vwap_series(cs, basic.utc_day_start(cs[-1].start)) if source == "coinbase" else None
            keep = cs[-limit:]
            first = len(cs) - len(keep)
            for i in range(first, len(cs)):
                t = cs[i].start
                for name, arr in (("ema9", e9), ("ema21", e21), ("vwap", vw)):
                    if arr is None:
                        continue
                    v = arr[i]
                    if np.isfinite(v):
                        overlays[name].append({"time": t, "value": float(v)})
            cs = keep
        out: dict[str, Any] = {"tf": tf, "source": source, "candles": to_jsonable(cs), "overlays": overlays, "meta": meta}
        if source == "brti":
            out["brti_avg60"] = [{"time": t, "value": v} for t, v in list(self.hub.brti_avg60)[-3601:]]
        return out

    def scenario(self, btc_price: float, horizon_s: float) -> dict:
        """What-if: theoretical contract values if the official BRTI is `btc_price` after `horizon_s`."""
        m, now = self.hub.market, self.clock.now()
        if m is None or m.strike is None:
            raise NotReady("no active market / price yet")
        if now >= m.close_ts:
            raise NotReady("market closed; awaiting the next one")
        spot = self.official_now(now)
        if spot is None:
            raise NotReady(OFFICIAL_PRICE_UNAVAILABLE)
        pm = self._pricing_market(m)
        observed = window_observed(pm, now, self.hub.spot_by_sec).values
        out = scenario_value(
            float(btc_price), float(horizon_s), spot, m.strike, now, pm.close_ts, self.vol.sigma_or_default(),
            observed, self._pricing_settings(now), 0.0, True, int(m.settlement_window_s or 60),
        )
        out["btc_price"] = float(btc_price)
        out["basis"] = 0.0
        return out

    def list_signals(self, limit: int = 200) -> list[dict]:
        if self.store is not None:
            return to_jsonable(self.store.list_signals(limit=limit))
        return to_jsonable(sorted(self.signals.values(), key=lambda s: s.ts, reverse=True)[:limit])

    def list_exit_alerts(self, limit: int = 200) -> list[dict]:
        if self.store is not None:
            return to_jsonable(self.store.list_exit_alerts(limit=limit))
        return to_jsonable(sorted(self.exit_alerts, key=lambda a: a.ts, reverse=True)[:limit])

    def list_paper_trades(self, limit: Optional[int] = None, policy: Optional[str] = None) -> list[PaperTrade]:
        if self.store is not None:
            return self.store.list_paper_trades(limit, policy)
        ts = sorted(self.paper.all_trades(), key=lambda t: (t.entry_ts or t.exit_ts or 0.0), reverse=True)
        if policy:
            ts = [t for t in ts if t.policy == policy]
        return ts if limit is None else ts[:limit]

    def metrics(self) -> dict:
        """Primary-policy metrics (back-compat shape) plus `by_policy`; signals are counted once."""
        pp = self.settings.paper
        return to_jsonable(full_metrics(self.list_paper_trades(), self.signals_total, pp.primary_policy, [d["name"] for d in pp.exit_policies]))

    def compare(self) -> list[dict]:
        return to_jsonable(compare_policies(self.list_paper_trades(), [p["name"] for p in self.settings.paper.exit_policies]))

    # ------------------------------------------------------------------ configuration
    def get_config(self) -> dict:
        return self.settings.model_dump()

    def apply_config(self, partial: dict) -> dict:
        """Validate, apply live, persist. Raises ConfigError with pydantic-style errors."""
        if not isinstance(partial, dict):
            raise ConfigError([{"loc": [], "msg": "body must be a JSON object", "type": "type_error"}])
        unknown = _unknown_keys(Settings, partial)
        if unknown:
            raise ConfigError(unknown)
        try:
            new = self.settings.merged(partial)
        except ValidationError as e:
            raise ConfigError(json.loads(json.dumps(e.errors(include_url=False, include_context=False), default=str)))
        old = self.settings
        self.settings = new
        self.hub.settings = new
        self.analyzer.settings = new
        self.scanner.update_settings(new)
        self.paper.settings = new
        if new.pricing != old.pricing and (
            new.pricing.vol_halflife_s != old.pricing.vol_halflife_s
            or new.pricing.vol_floor_annual != old.pricing.vol_floor_annual
            or new.pricing.vol_cap_annual != old.pricing.vol_cap_annual
        ):
            self.vol = EwmaVolEstimator.from_cfg(new.pricing, long=False)
            self._last_vol_ts = 0.0
            self.prime_from_candles()
        self._config_hash = new.config_hash()
        if self.store is not None:
            try:
                cur = self.store.get_config_overrides()
                self.store.set_config_overrides(_deep_merge(cur, partial))
            except Exception:  # noqa: BLE001
                log.exception("could not persist config overrides")
        restart = [k for k in ("app", "candles", "coinbase", "kalshi") if k in partial]
        if restart:
            log.warning("config sections %s changed; some settings only take effect after a restart", restart)
        log.info("config updated: %s", sorted(partial))
        return new.model_dump()


def _resolve(path: str) -> Path:
    """Relative paths are anchored at the repository root (not the current directory)."""
    p = Path(path)
    return p if p.is_absolute() else ROOT_DIR / p


def _data_path(settings: Settings, sub: str) -> Path:
    return _resolve(settings.app.data_dir) / sub


DEFAULT_SQLITE = "data/btc_edge.sqlite"


def sqlite_path_for(settings: Settings) -> Path:
    """SQLite file of this run. Mock mode never writes to the live database: with the default path it uses a separate
    `*_mock.sqlite` (an explicitly configured path is respected)."""
    p = settings.app.sqlite_path
    if settings.app.data_mode == "mock" and Path(p) == Path(DEFAULT_SQLITE):
        p = str(Path(p).with_name(Path(p).stem + "_mock" + Path(p).suffix))
    return _resolve(p)
