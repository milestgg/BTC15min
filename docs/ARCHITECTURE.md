# BTC Edge Engine — Architecture & Module Contracts

This document is the contract between modules. Shared types live in
`backend/core/models.py`; all configuration lives in `backend/core/config.py`
(defaults) + `config/settings.yaml` (overrides). **Read both before writing code.**

## 0. Global rules

- Python 3.12, type hints everywhere, `from __future__ import annotations`.
- **Pure, deterministic analysis.** Every analysis/pricing/scanner function takes
  `now: float` explicitly. Never call `time.time()` inside analysis, pricing,
  scanner, or paper-trading logic — only ingestion and the engine loop read the
  wall clock (through `backend/core/clock.py`). This makes historical replay
  reproducible and prevents look-ahead.
- **No look-ahead.** Only closed candles (`Candle.closed == True`) are used for
  swing/structure/FVG detection, plus the current forming candle where a rule
  explicitly needs live price (e.g. sweep reclaim). A swing point with
  `right` confirmation bars is knowable only at
  `swing_candle.start + (right + 1) * interval` → `SwingPoint.confirmed_ts`.
- No ML. NumPy/SciPy only for math.
- Kalshi prices are dollars (floats in [0,1]). Ticks: 0.01 between 0.10–0.90 and
  0.001 outside (`price_level_structure: tapered_deci_cent`, see `KalshiMarket.price_ranges`).
- `UP` = YES, `DOWN` = NO. Entry always at executable **ask**, exit at executable **bid**.
- Logging via `logging.getLogger(__name__)`; no prints.
- Unit tests in `tests/` with pytest (`pytest-asyncio` for async). Every math
  function and indicator gets tests.
- Do not run `git commit` / `git push`.

## 1. Verified external facts (against Kalshi's documented behavior)

### Kalshi
- REST (public, no auth for market data): `https://api.elections.kalshi.com/trade-api/v2`
  (also `https://external-api.kalshi.com/trade-api/v2`).
  - `GET /series/KXBTC15M` → `{"series": {..., "fee_type": "quadratic", "fee_multiplier": 1, "frequency": "fifteen_min", "settlement_sources": [{"name":"CF Benchmarks"}]}}`
  - `GET /markets?series_ticker=KXBTC15M&status=open&limit=100` → `{"markets":[...], "cursor": ""}`.
    Market fields used: `ticker` (e.g. `KXBTC15M-26DEC120430-30`), `event_ticker`, `title`,
    `yes_sub_title` ("Target Price: $47,712.59"), `open_time`, `close_time`,
    `expected_expiration_time` (RFC3339), `status` (`active` when tradable; filter
    value `open`), `strike_type` (`greater_or_equal`), `floor_strike` (float, may be
    null very briefly at open), `price_ranges`, `rules_primary`, `rules_secondary`,
    `yes_bid_dollars`/`yes_ask_dollars`/`no_bid_dollars`/`no_ask_dollars` (strings),
    `volume_fp`, `open_interest_fp` (strings). Responses can be cached a few seconds.
  - `GET /markets/{ticker}` → `{"market": {...}}`.
  - `GET /markets/{ticker}/orderbook?depth=N` → `{"orderbook_fp": {"yes_dollars": [["0.0700","4672.99"], ...], "no_dollars": [...]}}`.
    Only **bids** per side; arrays **ascending** (best bid is LAST). YES ask = 1 − best NO bid.
  - `GET /markets/trades?ticker=...&limit=N&min_ts=<unix s>` → `{"trades":[{"trade_id","ticker","count_fp","yes_price_dollars","no_price_dollars","taker_outcome_side":"yes|no","taker_book_side":"bid|ask","created_time","is_block_trade"}], "cursor"}`.
- WebSocket `wss://api.elections.kalshi.com/trade-api/ws/v2` — **auth required on
  handshake even for public channels**. Headers `KALSHI-ACCESS-KEY`,
  `KALSHI-ACCESS-TIMESTAMP` (unix ms), `KALSHI-ACCESS-SIGNATURE` = base64(RSA-PSS
  SHA256, MGF1-SHA256, salt = digest length) over `timestamp + "GET" + "/trade-api/ws/v2"`.
  - Subscribe: `{"id":1,"cmd":"subscribe","params":{"channels":["orderbook_delta"],"market_ticker":"<T>","use_yes_price":false}}`;
    also `"ticker"`, `"trade"` with `market_tickers`.
  - `orderbook_snapshot`: `{"type","sid","seq","msg":{"market_ticker","yes_dollars_fp":[[p,c]...],"no_dollars_fp":[...]}}` (a side's key omitted when empty).
  - `orderbook_delta`: `{"type","sid","seq","msg":{"market_ticker","price_dollars","delta_fp","side":"yes|no","ts_ms"}}`.
    `seq` contiguous per sid → on gap send `{"id":n,"cmd":"update_subscription","params":{"sids":[sid],"action":"get_snapshot"}}` or resubscribe.
  - `trade`: `msg: {trade_id, market_ticker, yes_price_dollars, no_price_dollars, count_fp, taker_outcome_side, ts_ms}`.
  - Server pings every 10 s idle (websockets lib auto-pongs). Reconnect with backoff on close; sids don't carry over.
- **Settlement (KXBTC15M rules_primary):** YES iff the simple average of the sixty
  seconds of CF Benchmarks **BRTI** before close ≥ the simple average of the sixty
  seconds of BRTI before open. `floor_strike` is that opening average. Final value
  rounded to 2 dp. **Coinbase spot ≠ BRTI** (BRTI is a multi-exchange index) → official BRTI
  data from Kalshi (the raw per-second print) is the ONLY price the engine decides on; there is no basis and no Coinbase proxy price (see §3.4a, §3.7).
- Fees: series `fee_type: quadratic`, `fee_multiplier: 1`. Model fee per order =
  `ceil_to_cent(coef * C * P * (1-P)) * multiplier` with coef 0.07 taker / 0.0175
  maker (configurable; confirm against Kalshi's published fee schedule).

### Official BRTI via Kalshi (verified against Kalshi's documented behavior)
- **Public, no auth:** `GET /trade-api/v2/live_data/events/{event_ticker}` → `{"live_data": {"type","details","is_historical","default_range","range_options"}}`;
  `details`: `coin`, `event_ticker`, `maturity_ts_ms` (= market close), `candlesticks {"1M": [...]}`, `timeseries: [{"t": unix_ms, "v": float}]` (3601 points, 1 s apart, last hour).
  **`v` is the rolling 60 s average of BRTI ending at `t`** (mean of per-second BRTI stamped `t-59..t`): `v(close-1 s) == expiration_value` and `v(open-1 s) == floor_strike`
  exactly (6 settled markets). Newest point is ~1-3 s old when polled.
- **Auth:** WS channel `cfbenchmarks_value`: subscribe `{"cmd":"subscribe","params":{"channels":["cfbenchmarks_value"],"index_ids":["BRTI"]}}`; messages
  `{"type":"cfbenchmarks_value","sid","seq","sending_ts_ms","msg":{"index_id","received_at"(ms),"data"(raw CF frame as a STRING: {"type":"value","id":"BRTI","time":ms,"value":"68000.12"}),
  "avg_60s_data":{value,window_size,window_start_ts_ms,window_end_ts_exclusive},"last_60s_windowed_average_15min"(only in the final minute)}}`.
  `avg_60s_data` is Kalshi's trailing average over `[ts-60 s, ts)` (a different convention from live_data) and is not used for settlement logic.
- CF Benchmarks' own feeds need a licence and must not be scraped.

### Coinbase (Advanced Trade, public market data, no auth)
- WS `wss://advanced-trade-ws.coinbase.com`; must subscribe within 5 s; one channel per subscribe message:
  `{"type":"subscribe","channel":"level2","product_ids":["BTC-USD"]}`, same for `market_trades`, `ticker`; `{"type":"subscribe","channel":"heartbeats"}`.
- Envelope: `{"channel", "timestamp", "sequence_num", "events":[...]}`. `sequence_num` is
  **per connection** — a gap ⇒ dropped message ⇒ reconnect to resync the book.
- level2 → envelope channel `l2_data`; events `{type:"snapshot"|"update", product_id, updates:[{side:"bid"|"offer", event_time, price_level, new_quantity}]}`;
  `new_quantity` is absolute; `"0"` removes the level.
- market_trades → `events[].trades[]: {trade_id, product_id, price, size, side:"BUY"|"SELL", time}`;
  **`side` is the MAKER side** → aggressor = opposite (maker SELL ⇒ taker buy).
- heartbeats → `events[]: {current_time, heartbeat_counter}` every 1 s. Channels idle-close after 60–90 s without heartbeats subscription.
- Use two connections: (A) `level2` + `heartbeats`; (B) `market_trades` + `ticker` + `heartbeats`.
- REST candles (public): `GET https://api.coinbase.com/api/v3/brokerage/market/products/BTC-USD/candles?start=<unix>&end=<unix>&granularity=ONE_MINUTE|FIVE_MINUTE|FIFTEEN_MINUTE&limit=350`
  → `{"candles":[{"start","low","high","open","close","volume"}]}` (strings; sort by start yourself). Max 350 per request. No aggressor split in history (buy/sell volume = 0 for backfilled candles).

## 2. Directory ownership

| Path | Owner (build phase) |
|---|---|
| `backend/core/` (models, config) | orchestrator — **do not rename/remove fields**; may add optional fields |
| `backend/core/clock.py`, `backend/core/logging_setup.py` | ingestion worker |
| `backend/ingestion/`, `backend/storage/` | ingestion worker |
| `backend/indicators/`, `backend/market_structure/`, `backend/reversal_engine/` | analysis worker |
| `backend/pricing/`, `backend/opportunity_scanner/`, `backend/paper_trading/` | pricing worker |
| `backend/api/`, `backend/main.py`, replay CLI | integration worker |
| `frontend/` | frontend worker |
| `tests/test_<module>_*.py` | each worker for its modules |

## 3. Module interfaces

### 3.1 Ingestion (`backend/ingestion`)
```python
# candles.py
class CandleAggregator:
    def __init__(self, intervals: list[int], max_history: dict[int, int], fill_gaps: bool = True): ...
    def on_trade(self, t: Trade) -> None             # updates every interval's forming candle; closes finished buckets
    def on_time(self, now: float) -> None            # closes buckets whose end <= now even with no trades (flat fill)
    def load_backfill(self, interval: int, candles: list[Candle]) -> None
    def get(self, interval: int, limit: int | None = None, include_forming: bool = True) -> list[Candle]  # oldest→newest
    def forming(self, interval: int) -> Candle | None

# orderbook.py
class L2OrderBook:      # Coinbase
    def apply_snapshot(self, bids: list[PriceLevel], asks: list[PriceLevel], ts: float) -> None
    def apply_update(self, side: Literal["bid","ask"], price: float, size: float, ts: float) -> None
    def snapshot(self, depth: int) -> BookSnapshot
class KalshiOrderBook:
    def apply_snapshot(self, ticker: str, yes: list[PriceLevel], no: list[PriceLevel], seq: int, ts: float) -> None
    def apply_delta(self, side: Literal["yes","no"], price: float, delta: float, seq: int, ts: float) -> bool  # False on seq gap
    def to_book(self) -> KalshiBook

# hub.py  — the single object the engine reads from
class MarketDataHub:
    settings: Settings
    candles: CandleAggregator
    recent_trades: collections.deque[Trade]          # last coinbase.recent_trades_window_s seconds
    btc_book: BookSnapshot | None
    last_price: float | None                         # last trade price
    market: KalshiMarket | None                      # current active KXBTC15M market
    kalshi_book: KalshiBook | None
    kalshi_trades: collections.deque[KalshiTrade]
    health: dict[str, FeedHealth]                    # keys: "coinbase_l2", "coinbase_trades", "kalshi_market", "kalshi_book"
    mode: Literal["mock","live"]
    def add_market_listener(self, cb: Callable[[KalshiMarket | None, KalshiMarket], None]) -> None
    def add_event_listener(self, cb: Callable[[str, dict], None]) -> None   # raw events for the recorder
    def data_ok(self, now: float) -> tuple[bool, list[str]]                 # False + reasons if any required feed stale/invalid
    async def start(self) -> None   # launches live or mock feeds per settings.app.data_mode
    async def stop(self) -> None
```
Live feeds: `coinbase_ws.py` (`CoinbaseFeed`), `coinbase_rest.py` (`fetch_candles`),
`kalshi_auth.py` (`sign_ws_headers(key_id, private_key_pem_path, method, path) -> dict`),
`kalshi_rest.py` (`KalshiRestClient` with `get_series/get_markets/get_market/get_orderbook/get_trades`),
`kalshi_ws.py` (`KalshiWsFeed`), `market_discovery.py` (`MarketDiscovery`: picks the market with
`open_ts <= now < close_ts`, polls, transitions automatically at close, retries until `floor_strike` present),
`kalshi_feed.py` (WS if credentials else REST polling), `health.py`.
Mock: `mock_feeds.py` — `MockBtcFeed` (GBM + regime switches + periodic liquidity-sweep patterns, synthetic
L2 book and aggressor trades ~5–20/s) and `MockKalshiFeed` (a new market every wall-clock 15-min boundary,
strike = mean of the mock price over the 60 s before open; book quoted around a noisy fair value with
occasional deliberate mispricings, 1–3 cent spreads, tapered ticks). About 60 % of the engineered sweeps are "textbook" capitulation reversals
(rally → steady sell-off into a swing low → sweep → absorption → reclaim → trending displacement) during which the mock Kalshi quotes go briefly stale. Mock markets have `is_mock=True`
and tickers prefixed `MOCK-`. Mock mode must exercise every code path (sweeps, FVGs, signals).

Time sync: track `latency_ms = local_recv - exchange_ts` and an EWMA clock offset per feed in `FeedHealth`.
Stale detection: `stale = now - last_msg_ts > stale_after_s`. Order book gaps → `gaps += 1`, mark book
`valid=False` until resynced.

### 3.2 Storage (`backend/storage`)
```python
class SqliteStore:   # sqlite3 stdlib, WAL mode, thread-safe via a lock; tables: signals, exit_alerts, paper_trades, config_overrides, no_trade_log(optional)
    def __init__(self, path: str): ...
    def save_signal(self, s: Signal) -> None; def update_signal(self, s: Signal) -> None
    def list_signals(self, limit: int = 200, ticker: str | None = None) -> list[Signal]
    def save_exit_alert(self, a: ExitAlert) -> None; def list_exit_alerts(self, limit: int = 200) -> list[ExitAlert]
    def save_paper_trade(self, t: PaperTrade) -> None   # upsert by id
    def list_paper_trades(self, limit: int | None = None) -> list[PaperTrade]
    def get_config_overrides(self) -> dict; def set_config_overrides(self, d: dict) -> None
class RawEventRecorder:  # pyarrow; buffered; flush every N s / M rows
    def __init__(self, root: str = "data/raw"): ...
    def record(self, kind: str, ts: float, payload: dict) -> None   # kinds: btc_trade, btc_book, kalshi_market, kalshi_book, kalshi_trade
    def flush(self) -> None; def close(self) -> None
def iter_raw_events(root: str, start: float | None, end: float | None) -> Iterator[tuple[float, str, dict]]  # chronological merge across kinds
```
Parquet layout: `data/raw/<kind>/date=YYYY-MM-DD/part-<epoch>.parquet`, columns `ts: float64, kind: string, payload: string(JSON)`.
BTC book recorded as top-25 levels/side once per second; Kalshi book recorded on every change (throttled ≤ 4/s).

### 3.3 Analysis (`backend/indicators`, `backend/market_structure`, `backend/reversal_engine`)
```python
# indicators/basic.py  (numpy arrays in, arrays out; NaN where undefined)
def ema(x, period) ; def rsi(close, period=14) ; def atr(high, low, close, period=14)
def vwap(candles: list[Candle], session_start: float) -> float | None   # typical-price VWAP since session start (UTC day)
def vwap_series(candles, session_start) -> np.ndarray
def log_returns(close) ; def realized_vol(close, interval_s, window) -> annualized float
def zscore(x, window) -> np.ndarray
# indicators/orderflow.py
def order_book_imbalance(book: BookSnapshot, depth_levels: int, max_distance_bps: float) -> float | None
def compute_orderflow(trades: Sequence[Trade], book: BookSnapshot | None, candles_1s: list[Candle], candles_60: list[Candle], now: float, cfg: OrderFlowCfg, atr: float | None, prev: OrderFlowState | None = None) -> OrderFlowState
# indicators/levels.py
def compute_zones(candles_by_tf: dict[int, list[Candle]], book: BookSnapshot | None, vwap: float | None, price: float, now: float, cfg: LevelsCfg, atr: float) -> list[Zone]
# indicators/fvg.py
def detect_fvgs(candles: list[Candle], timeframe: int, price: float, cfg: FvgCfg, atr: float) -> list[FVG]   # closed candles; tracks fill/invalidation after creation
# indicators/liquidity.py
def find_liquidity_levels(candles_by_tf, now, cfg: LiquidityCfg, atr: float) -> list[LiquidityLevel]
def detect_sweeps(candles_by_tf, levels: list[LiquidityLevel], orderflow: OrderFlowState, now: float, cfg: LiquidityCfg, atr: float) -> list[Sweep]
# market_structure/swings.py, structure.py
def detect_swings(candles: list[Candle], left: int, right: int, timeframe: int) -> list[SwingPoint]   # closed candles only; confirmed_ts set
def analyze_structure(candles: list[Candle], timeframe: int, cfg: StructureCfg, atr: float) -> StructureState
# reversal_engine/scoring.py
def score_reversal(direction: Bias, ctx: ReversalContext, cfg: ReversalCfg) -> ReversalScore
def classify(score: float) -> str   # 0–39 Weak, 40–59 Developing, 60–74 Moderate, 75–89 Strong, 90–100 Very strong
# reversal_engine/analyzer.py — THE entry point the engine calls each tick
class Analyzer:
    def __init__(self, settings: Settings): ...
    def run(self, candles_by_tf: dict[int, list[Candle]], trades: Sequence[Trade], book: BookSnapshot | None, price: float, now: float, data_ok: bool, stale_reasons: list[str], strike: float | None = None) -> AnalysisSnapshot
```
`AnalysisSnapshot.targets_up/targets_down`: sorted nearest-first candidate BTC targets
(`{"price","source","label"}`) from active FVG boundaries, opposing zones, and unswept liquidity levels.
Nearest support/resistance are relative to current price; the analyzer must also be able to report
the nearest zones relative to the Kalshi strike (`targets` / helper `nearest_zones(zones, ref)`).

Scoring rules: each factor returns points in `[0, weight]` with human-readable reasons; disabled factors
score 0 with `enabled=False`. Correlation groups cap the summed points of their members. Penalties are
subtracted after caps; clamp to [0,100]. A `pending` sweep scores at most 40 % of the sweep weight AND
triggers `unconfirmed_sweep`; a `failed` sweep (breakout) scores 0. `stale_data` penalty zeroes the score
when `data_ok` is False. Thesis = one-sentence summary of top contributing factors.

### 3.4 Pricing (`backend/pricing`)
```python
# volatility.py
class EwmaVolEstimator:      # fed 1-second reference prices; per-second log-return variance, EWMA by half-life in seconds
    def __init__(self, halflife_s: float, floor_annual: float, cap_annual: float): ...
    def update(self, ts: float, price: float) -> None
    def sigma_per_sec(self) -> float | None
    def annualized(self) -> float | None
# reference.py
def window_observed(market, now, spot_by_sec, ...) -> WindowObs   # the official prints inside [close-59, now), forward-filled <= 30 s, with coverage
def settlement_from_prints(market, spot_by_sec, offset_s=1.0, min_coverage=0.8) -> float | None  # mean of the 60 official prints close-59..close (offset applied)
# fair_value.py
def settlement_distribution(ref_price: float, now: float, close_ts: float, sigma_abs_per_sec: float, observed: Sequence[float], window_s: int = 60, extra_sd: float = 0.0) -> tuple[float, float]  # (mean, sd) of the 60-sample average
def prob_up(mean: float, sd: float, strike: float) -> float     # P(avg >= strike); sd→0 ⇒ step function
def compute_fair_value(ref_price, strike, now, close_ts, sigma_per_sec_log, observed, cfg: PricingCfg, basis: float, basis_known: bool, window_s: int = 60) -> FairValue
# fees.py
def kalshi_fee(price: float, contracts: float, coefficient: float = 0.07, multiplier: float = 1.0, rounding: str = "cent") -> float  # $ for the order
# execution.py
def contract_quote(book: KalshiBook, direction: Direction, depth_ticks: int, now: float) -> ContractQuote
def walk_book(levels: list[PriceLevel], qty: float, side: Literal["buy","sell"], direction: Direction, fee_fn) -> ExecutionEstimate
def tick_size(price: float, price_ranges: list[dict] | None) -> float
# projection.py
def project_contract(direction, ref_price, strike, now, close_ts, sigma_per_sec_log, observed, target: float | None, target_source: str, invalidation: float | None, quote: ContractQuote, cfg: Settings, basis, basis_known) -> Projection
def scenario_grid(ref_price, strike, now, close_ts, sigma_per_sec_log, observed, prices: list[float], horizons: list[int], cfg: Settings, basis, basis_known) -> dict  # {"prices": [...], "horizons": [...], "up": [[...]], "down": [[...]]}
def scenario_value(btc_price: float, horizon_s: float, ...) -> dict   # used by POST /api/scenario
```
**Settlement model** (arithmetic Brownian motion on the reference price, σ_abs = ref·σ_log, Δ = 1 s, n = 60 samples):
- Before the window (τ > 60): gap g = τ − 60. A ~ N(ref, σ_abs²·[g + Δ(n+1)(2n+1)/(6n)] + extra_sd²).
- Inside the window: m samples observed (sum S_obs), k = n − m remaining.
  A ~ N((S_obs + k·ref)/n, σ_abs²·Δ·k(k+1)(2k+1)/(6n²) + (k/n)²·extra_sd²).
- P(UP) = 1 − Φ((K − mean)/sd) (tie at ≥ counts as UP). Uncertainty band: recompute with σ × each `vol_multipliers`.
- `extra_sd` = `pricing.official_extra_sd` (0.0): the official print is exact, there is no basis uncertainty. (`basis`/`basis_known` arguments remain in the signatures for compatibility; the engine always passes `0.0, True`.)
- No directional adjustments from indicators — ever.
- Greeks by finite difference: Δ per +$100, θ per minute.

**Projection** to (target X, horizon h): new now' = now + h, path from ref to X assumed linear for
any samples that fall inside the averaging window before now'. Theoretical value at (X, τ−h).
Conservative exit bid = theoretical − max(current half-spread, `min_exit_half_spread`) − `exit_slippage_ticks`·tick,
floored at 0. Invalidation value: price = invalidation level, horizon = `invalidation_horizon_s`.

### 3.4a Official BRTI integration
```python
# ingestion/brti_feed.py
parse_live_data(resp) -> LiveData(event_ticker, maturity_ts, points=[(sec, rolling_avg60)])
parse_cfb_message(ws_msg, index_id="BRTI") -> BrtiPrint(ts, value, received_at, avg_60s, window15) | None   # raw CF frame in msg.data (string)
class BrtiRestFeed(hub, client)      # live_data poll every kalshi.brti_poll_s, backfill on (re)start/market change, exp. backoff on 429/5xx
class SettlementChecker(hub, client) # after close: GET /markets/{ticker} until result/expiration_value -> hub.on_settlement_result
class MockBrtiFeed(hub, mock_btc)    # MOCK only: BRTI = mock mid + offset + 0.6 USD/s noise; published as raw prints (flagged mock) + avg60
# hub.py
hub.brti_avg60 / hub.avg60_by_sec   # Kalshi rolling 60 s average: CROSS-CHECK only (never a price)
hub.brti_spot: deque[(ts, value)]; hub.spot_by_sec           # official raw 1 s prints (the price)
hub.brti_candles = CandleAggregator(fill_gaps=False)         # official BRTI candles, built from the 1 s prints; gaps stay gaps
hub.on_brti_spot(ts, value, recv_ts) / on_brti_avg60(points, recv_ts) / on_settlement_result(ticker, expiration_value, result)
hub.load_official_history(prints)                            # startup backfill (candles + spot_by_sec), no freshness / health effect
hub.official_spot(now) -> (ts, value) | None                 # newest print, only if received <= kalshi.official_spot_max_age_s (3 s) ago AND from the official WS
hub.brti_source(now) -> "kalshi_ws_raw" | "kalshi_live_data_avg60" | "none"
# raw events (recorded + replayed through apply_raw_event): brti_avg60 {ts, points}, brti_spot {ts, t, value}, kalshi_settlement {ts, ticker, expiration_value, result}
# api/engine.py: backfill_official_history(root, now)  # live mode only: reads recorded brti_spot events from data/raw READ-ONLY (mock-flagged ones skipped, <= 24 h)
```
Conventions: the sample stamped second `s` is the BRTI value of that second; `floor_strike = avg60(open-1)`;
`settlement = round(mean(prints close-59 .. close-1 shifted), 2)`: the pricing functions model 60 samples at `close_eff-59 .. close_eff`, so the engine passes
`close_eff = close - pricing.settle_sample_offset_s (1 s)` as `close_ts` (`Engine._pricing_market`); `FairValue.tau_s` is still reported to the real close.
**No fallbacks.** The engine's price is `hub.official_spot(now)`. If it is missing, stale (> 3 s) or the source is not the official WS, `data_ok` is False with
the reason **"Official BRTI price unavailable"** (first in `disabled_reasons`; `/api/state btc.official_available=false`), no signal is emitted and the chart's
BRTI source reports `meta.price_source = "unavailable"`. A hole in the observed part of the settlement window (coverage < `pricing.window_min_coverage` with
>= 5 samples expected) also disables signals ("settlement window: only X/Y official BRTI prints seen").
Vol: the EWMA estimator is fed every official print once (`Engine._consume_prints`).
Settlement: expired markets use `hub.settlements[ticker].expiration_value` if known, else the average of the official raw prints, else (last resort) Kalshi's `avg60(close-1)`;
paper trades settled from our value are reconciled against Kalshi's `result` (`PaperTrader.reconcile`); `_reconcile_settlements` also cross-checks the raw-print average and avg60 against `expiration_value`.

### 3.5 Opportunity scanner (`backend/opportunity_scanner`)
```python
def evaluate_contract(direction, analysis: AnalysisSnapshot, fv: FairValue, quote: ContractQuote, book: KalshiBook, market: KalshiMarket, projection: Projection, now: float, settings: Settings) -> ContractEvaluation
class OpportunityScanner:
    def __init__(self, settings: Settings): ...
    def step(self, now, analysis, fv, book, market, projections: dict[Direction, Projection], data_ok: bool, data_reasons: list[str]) -> ScanResult
    # ScanResult (dataclass in scanner.py): evaluations: dict[Direction, ContractEvaluation], new_signals: list[Signal], exit_alerts: list[ExitAlert], active_signals: list[Signal], no_trade_reasons: list[str]
    def on_market_change(self, new_market: KalshiMarket) -> None   # expire signals of the old market
```
- UP uses the **bullish** reversal score, DOWN the **bearish** one.
- BTC target for UP = nearest meaningful `targets_up` beyond a minimum distance; invalidation = below the swept
  extreme / nearest support minus `invalidation_buffer_atr`·ATR. Inverse for DOWN.
- Components (each normalized to 0–1): reversal = score/100; valuation = max(clip(undervaluation/valuation_full_scale),
  clip(undervaluation_pct/valuation_full_scale_pct)); upside = max(clip(net_upside/upside_full_scale),
  clip(net_upside_pct/upside_full_scale_pct)); liquidity = 0.5·spread_score + 0.5·depth_score;
  time = clip((τ − min_time)/(time_full_score_s − min_time)). Opportunity = 100·Σ wᵢ·cᵢ / Σ wᵢ.
- setup_type: `combined` if undervaluation ≥ display min (cents OR `undervaluation_display_min_pct` of ask; the LOW end of the
  volatility band must also be ≥ ask) AND reversal ≥ display min; `settlement_undervaluation`
  if only the first; `reversal_opportunity` if only the second (and upside positive); else `none`.
- Qualifying signal gates (all must pass; failures go to `failed_gates`): data_ok; reversal ≥ min; opportunity ≥ min;
  undervaluation ≥ min **cents OR ≥ `min_undervaluation_pct` of the ask**; net_upside ≥ min **cents OR ≥ `min_net_upside_pct`** of
  (entry ask + entry fee per contract); spread ≤ max; R:R ≥ min; τ ≥ min_time; entry price within bounds;
  enough ask depth for `contracts_per_trade`; no active signal same market+direction; cooldown elapsed.
- R:R = net_upside / downside where downside = entry cost − max(invalidation exit value, stop-loss exit value) (exit value = bid − exit fee/ct):
  the hard stop caps the modeled downside, and when no invalidation bid exists the stop alone defines it.
- **Hard stop-loss** (`exits.stop_loss_enabled`, `stop_loss_pct`, default 50 %, valid range 0 < pct < 1; `stop_no_bid_s` default 3 s):
  `stop_loss_bid` = the HIGHEST valid tick p (tapered ticks, floored at the minimum tick) with
  `entry_cost − (p − exit_fee(p)/qty) ≥ pct·entry_cost`, `entry_cost = entry_avg_ask + entry_fee_pc` (`pricing.execution.stop_loss_bid`, same
  cent-rounded fee as take_profit_bid). Example: entry 6.0¢ × 10 → cost 6.4¢/ct; −50 % means net proceeds ≤ 3.2¢/ct; at 3.5¢ the exit fee is 3¢ on
  10 (0.3¢/ct) so 3.5¢ − 0.3¢ = 3.2¢ ⇒ stop = **3.5¢** (3.6¢ would lose only 48 %). Stored on `ContractEvaluation`, `Signal` (`stop_loss_bid`,
  `stop_loss_pct`) and `PaperTrade`; explanation line "Stop loss at 3.5¢ (−50% after fees)". **A stop cannot guarantee the fill price**: on a gap or an
  empty book the exit fills below the stop (or not at all). Paper fills walk the real recorded bid side, so that slippage is modeled; a trade that
  cannot sell (no bids) until settlement is recorded as `settled_no_exit`.
- **Take-profit** (`exits.take_profit_enabled`, `take_profit_pct`, default 40 %): `take_profit_bid` = lowest valid tick price p (tapered
  ticks via `market.price_ranges`/`tick_size`, capped at 0.99) with `p − entry_avg − entry_fee_pc − exit_fee(p)/qty ≥ pct·(entry_avg + entry_fee_pc)`
  (`pricing.execution.take_profit_bid`, same cent-rounded fee as everywhere). Example: entry 6.0¢ × 10 → entry fee 4¢ (0.4¢/ct), cost 6.4¢/ct,
  need +2.56¢ net → TP bid 9.7¢ (exit fee 7¢ on 10 ⇒ 0.7¢/ct; 9.6¢ would net only +2.5¢).
- `effective_exit_bid = min(projected_exit_bid, take_profit_bid)` (you sell at TP once reached). Net upside = effective_exit_bid − entry avg ask
  (walked for qty) − entry fee − exit fee (per contract); R:R and the upside component use it. `projected_exit_bid` stays for display.
  `net_upside_pct`/`undervaluation_pct` are stored on `ContractEvaluation` and `Signal`. Because the exit is capped at TP, keep
  `min_net_upside_pct ≤ take_profit_pct` (`Settings.config_warnings()` warns at load/replay).
- Exits (`exits.py`): `check_exits(signal, now, analysis, fv, quote, ..., defensive_only=False) -> ExitAlert | None`. Order: expiry,
  **stop_loss** (best bid ≤ `signal.stop_loss_bid`, or no bid at all for `stop_no_bid_s` — detail "no bids"; needs only the book, so it runs even when
  data is stale), invalidation, **take_profit** (best bid ≥ `signal.take_profit_bid`), target_bid, btc_target, edge_lost, reversal_decay, orderflow_flip,
  max_hold. `stop_loss` is defensive. `defensive_only=True` skips the profit-type reasons (take_profit, target_bid, btc_target, edge_lost).
- NO TRADE state: when no qualifying signal, `no_trade_reasons` lists the dominant failed gates for both sides.
- **Entry-timing gates** (3.5a) are appended to the same `failed_gates` list by `OpportunityScanner.step` (they need the scanner's per-tick history, so they are
  not part of the pure `evaluate_contract`). The list is re-sorted most-limiting-first.

### 3.5a Entry-timing gates and the entry study (`opportunity_scanner/entry_features.py`, `entry_gates.py`, `backend/research/`)
Why: a random candidate entry pays the round-trip fee and the spread, so a score gate is only worth keeping if it measurably beats the all-candidates baseline. The entry study
(`docs/ENTRY_STUDY.md`) exists to test that offline, and the entry-timing gates are plain thresholds that can be checked the same way.
- `entry_features.py` (pure, `now` explicit): `EntryHistory` keeps a rolling per-tick series of the official BRTI analysis price and each side's best bid/mid
  (`OpportunityScanner.hist`, updated every `step`); `compute_entry_features(direction, analysis, hist, now, atr, settings, invalidation, target) -> EntryFeatures`
  returns the order-flow numbers signed toward the trade (CVD slope, book imbalance, aggressor imbalance), the contract bid/mid change over 5/15/30 s, the BTC move in the
  trade direction over 5/15/30/60 s (also in ATR), the newest CHoCH/BOS in the direction, the same-direction sweep (age, quality) and how many ATR price already is off
  its extreme, and the distances to invalidation / target in ATR. Look-backs older than 2.5 s from the wanted instant count as missing.
- `entry_gates.py`: `entry_gate_failures(direction, ev, analysis, hist, market, now, settings) -> [(shortfall, message)]`. Each gate is a plain threshold, OFF at its code
  default (0 / false) and set in `config/settings.yaml`: `contract_momentum_s` + `min_contract_momentum` (the bid must have risen by at least this over N s; 0 = "not
  falling"), `btc_momentum_s` + `min_btc_momentum_atr` (official BRTI move in the trade direction over N s, in ATR), `require_flow_alignment` + `min_flow_obi`,
  `require_confirmed_reversal` + `min_move_off_extreme_atr` (CHoCH/BOS in the direction OR price that many ATR off the swept extreme), `require_fv_low_above_ask` +
  `min_fv_low_edge` (robust edge: the LOW end of the volatility band of the fair value >= ask + edge), `min_invalidation_distance_atr`, `max_time_remaining_s`.
  A gate that cannot be evaluated (no history yet) FAILS: the engine never enters on a rule it cannot check. Messages start with a fixed phrase ("order flow against",
  "contract falling", "BTC not confirming", "reversal not confirmed", "edge not robust", "stop too close", "time remaining Ns > max") so replay diagnostics (gate key
  `entry_timing`) and the UI (`frontend/src/plainEnglish.ts`) can translate them. `NEUTRAL_OVERRIDES` switches every one off (the entry study uses it).
- `backend/research/entry_study.py` + `entry_analysis.py` (offline only, never imported by the engine): `CandidateCollector` hooks `run_replay(on_tick=...)`, creates a
  candidate per side every `--sample-s` seconds with only basic sanity (ask 0.03-0.90, spread <= max, time left >= min), trades each with a private `PaperTrader`
  (primary exit policy only, current exit rules, `check_exits` exactly as the scanner/engine call it, `PaperTrader.forget_signal` to prune finished candidates), records
  features and outcomes, and `entry_analysis.build_report` evaluates filters in-sample / out-of-sample with a window-clustered bootstrap. Output:
  `candidates.parquet/.csv`, `summary.md/.json`, `run_info.json`.

### 3.6 Paper trading (`backend/paper_trading`)
```python
class PaperTrader:
    def __init__(self, settings: Settings, on_update: Callable[[PaperTrade], None]): ...
    def on_signal(self, s: Signal, now: float) -> None          # schedules entry at now + execution_delay
    def on_exit_alert(self, a: ExitAlert, now: float) -> None    # schedules exit at now + delay
    def on_tick(self, now: float, book: KalshiBook | None, market: KalshiMarket | None, settle_estimate: float | None = None, settle_source: str = ..., fv: FairValue | None = None) -> None  # executes due fills by walking the book; updates MFE/MAE; handles expiry
    def open_trades(self) -> list[PaperTrade]
def compute_metrics(trades: list[PaperTrade], signals_total: int) -> dict   # totals, win rate, PnL, avg win/loss, profit factor, max drawdown, avg hold, by setup_type, by opportunity-score bucket (75-80, 80-85, 85-90, 90-100), MFE/MAE averages
```
**Sizing** (`paper.sizing_mode`, `paper.dollars_per_trade`): in `dollars` mode N = largest integer >= 1 with
`walk_cost(asks within max_entry_slippage of best, N) + fee_fn(avg, N) <= dollars_per_trade` (`size_for_budget` in `backend/pricing/execution.py`;
`plan_entry` is the single entry point used by `scanner._evaluate`, `PaperTrader._decide_entry`, replay and `resimulate`). The whole-order fee is
cent-rounded, so fee/contract varies with N and flows into `take_profit_bid` / `stop_loss_bid`. `Signal` / `ContractEvaluation` carry `quantity`, `budget`,
`stake`. N is decided once per signal at the fill-time book and shared by all policies; trim leg = floor(N x trim_fraction) (>= 1 when N >= 2), N == 1 means a
trim policy exits fully at its trim TP. `contracts` mode keeps the legacy fixed `paper.quantity` / `scanner.contracts_per_trade` (no slippage cap on the walk).
`compute_metrics` adds `avg_stake` and `return_on_stake` (net P&L / sum of entry cost incl. fee). `backend/paper_trading/resimulate.py` re-creates stored signals' trades under
the current settings from recorded raw events (single transaction per signal; `--dry-run`).

**Exit policies** (`paper.exit_policies`, `paper.primary_policy`): every signal opens one `PaperTrade` per policy (`policy` field) so exit
rules can be compared on identical signals and live books. The entry fill is decided once per signal and copied. Defaults: `full40`,
`full60`, `full80` (sell all at +N % net) and `trim40_run80` (sell 50 % at +40 %; the runner sells at +80 % or at breakeven net of fees on the
remainder once trimmed). Levels use `take_profit_bid` with the fee of the order actually placed (per-order cent rounding), so a
half-size order has its own fee. Each policy takes profit by itself from the live book every tick. Scanner exit alerts with a
**defensive** reason (stop_loss, invalidation, reversal_decay, orderflow_flip, max_hold, expiry) close ALL policies' open trades for the signal; **profit-type**
alerts (take_profit, target_bid, btc_target, edge_lost) do NOT (the scanner stops tracking a signal after any alert, so the engine keeps
running `check_exits(..., defensive_only=True)` for such "shadowed" signals via `PaperTrader.shadow_signals()`). `PaperTrade` also records
`peak_gain_pct` (best net-of-fees gain seen while open) and `exits` (each sell fill `{ts, qty, avg_price, fee, reason}`).
**Every trade also enforces its own stop** every tick from its own entry fill (`PaperTrade.stop_loss_bid`), independent of scanner tracking, so no
trade can sit past its stop; the runner after a trim uses the tighter of its breakeven stop and the hard stop. Policy trades also exit themselves
at `exits.expiry_buffer_s`, so none is carried into settlement. Metrics and the compare rows add `max_loss_pct` (worst single-trade net loss as a
fraction of entry cost) and `stopped_out` (trades closed by the stop); the replay table adds `stopped` and `max_loss%`.
`paper.exit_policies: []` restores the legacy single `default` trade that exits on any alert. Metrics: `compute_by_policy`,
`compare_policies`, `full_metrics` (primary policy in the classic shape + `by_policy` + `compare`; signals counted once).
Storage adds a `policy` column to `paper_trades` additively on startup (`SqliteStore._migrate`); legacy rows read as `default` and count toward
the primary policy. API: `GET /api/paper/trades?policy=`, `GET /api/paper/metrics` (primary + `by_policy`), `GET /api/paper/compare`.
Replay: `--profile PATH.yaml` (repeatable; see `config/profiles/`), `--json-out`, and a profile × exit-policy table.

**Hold to settlement** (`exits.hold_*`, `backend/pricing/hold.py`): `hold_confidence(fv, direction, use_band_low)` = lowest vol-band probability that the
contract finishes in the money (UP: `p_up_low`; DOWN: `1 - p_up_high`); `hold_step` applies hysteresis (enter >= `hold_enter_prob`, leave < `hold_exit_prob`).
Both the scanner signal (`check_exits`, `Signal.hold_*`; emits `hold_start`/`hold_end` events that are not exits) and each paper trade (`PaperTrader` gets the
shared `fv` in `on_tick`) keep their own state. In HOLD: `HOLD_SUPPRESSED` scanner reasons (take_profit, target_bid, btc_target, edge_lost, reversal_decay,
orderflow_flip, invalidation, max_hold, expiry) are ignored (the signal is shadowed so they re-fire when HOLD ends), the trader's own expiry buffer and full-exit
/ runner TP are skipped, a trim policy's trim still sells and only the remainder is held; the hard stop-loss and the runner breakeven stop stay active when bids exist,
and the no-bid stop is skipped only inside the final settlement window. Settlement uses the existing settle path: `exit_reason = held_to_settlement`, legs recorded in
`exits` (trim leg + settlement leg), no settlement fee in the fee model, reconciled to Kalshi's result (the settlement leg is corrected, the trim leg kept).
Metrics add `held_count/held_wins/held_losses/held_net_pnl`. RISK: a held contract can lose up to the full stake if BTC crosses back in the last seconds after bids
vanish; mitigated by the high-confidence entry, hysteresis, band-low confidence, and the stop-loss whenever bids exist.

Fill rules: entry walks the ask side at `now+delay` for `quantity`; if best ask > signal ask + `max_entry_slippage`
⇒ `not_filled`. Exit walks bids (partial fills allowed; unfilled remainder retried next tick). If the market
closes while open, settle at 1/0 using the final estimated settlement (flagged in `note`). Fees per §1.

### 3.7 API (`backend/api`) — integration worker
FastAPI app `backend.api.app:app`, launched by `python -m backend.main`.
- `GET /api/health` → `{status, mode, ts, signals_enabled, disabled_reasons, feeds: FeedHealth[], tick_count, tick_errors, tick_overruns}` (`status` is `ok` or `degraded`)
- `GET /api/state` → `StateSnapshot` (below)
- `GET /api/candles?tf=60&limit=500&source=brti|coinbase` → `{tf, source, meta, candles: Candle[], brti_avg60?, overlays: {vwap: [{time,value}], ema9: [...], ema21: [...]}}`
- `GET /api/config` → full Settings JSON (no secrets). `PUT /api/config` body: partial nested dict → validated (unknown keys rejected), applied live, persisted in SQLite `config_overrides` and re-applied on start; returns the full new settings, or `422 {"detail":[{"loc":[...],"msg","type"}]}`. `app/candles/coinbase/kalshi` changes need a restart to fully apply.
- `GET /api/signals?limit=200`, `GET /api/exit_alerts?limit=200` → bare JSON arrays, newest first
- `GET /api/paper/trades` → bare array of `PaperTrade`; `GET /api/paper/metrics` → `compute_metrics` dict
- `POST /api/scenario` `{btc_price, horizon_s}` (`btc_price` is an official BRTI price, exactly the engine's own space; 503 "Official BRTI price unavailable" if there is none) → `{btc_price, horizon_s, tau_after_s, up_value, down_value, up_low, up_high, mean, sd}`
- `WS /ws` → server pushes JSON messages: `{"type":"state","data":StateSnapshot}` every `state_push_interval_ms`;
  `{"type":"candle","tf":int,"source":"coinbase"|"brti","data":Candle}` for forming/closed candle updates of all intervals and both sources (throttled ≤ 4/s per tf);
  `{"type":"signal","data":Signal}` (re-sent when a signal's status changes); `{"type":"exit_alert","data":ExitAlert}`; `{"type":"paper_trade","data":PaperTrade}`. A `state` message is sent immediately on connect. The backend also serves `frontend/dist` at `/` (SPA fallback; `/api/*` and `/ws` take precedence).

```ts
interface StateSnapshot {
  ts: number; mode: "mock" | "live";
  btc: { price: number|null;            // the live official raw BRTI print (null when unavailable)
         price_source: "brti_official"|"unavailable"; official_available: boolean; official_unavailable_reason: string|null;
         brti_spot_ts: number|null; brti_spot_age_s: number|null;
         bid: number|null; ask: number|null; mid: number|null;   // Coinbase quote (flow reference only)
         ref_price: number|null; basis: 0; basis_known: true; strike_proxy: number|null /* == market.strike */;
         ts: number|null };
  market: (KalshiMarket & { tau_s: number }) | null;   // market.strike is the raw Kalshi floor_strike (BRTI-average scale)
  health: FeedHealth[]; signals_enabled: boolean; disabled_reasons: string[];
  regime: string;
  volatility: { sigma_per_sec: number|null; annualized: number|null; atr_60: number|null };
  indicators: Record<string, IndicatorState>;      // key = timeframe seconds as string
  analysis: { zones: Zone[]; liquidity_levels: LiquidityLevel[]; sweeps: Sweep[]; fvgs: FVG[];
              structure: Record<string, StructureState>; orderflow: OrderFlowState;
              bullish: ReversalScore|null; bearish: ReversalScore|null;
              nearest_support: Zone|null; nearest_resistance: Zone|null;
              nearest_support_to_strike: Zone|null; nearest_resistance_to_strike: Zone|null;
              targets_up: Target[]; targets_down: Target[] } | null;
  fair_value: FairValue | null;
  contracts: { UP: ContractEvaluation|null; DOWN: ContractEvaluation|null };
  projections: { UP: Projection|null; DOWN: Projection|null };
  scenario_grid: { prices: number[]; horizons: number[]; up: number[][]; down: number[][] } | null;  // up[i][j] = price i, horizon j
  no_trade: { active: boolean; reasons: string[] };
  active_signals: Signal[]; recent_exit_alerts: ExitAlert[];
  paper: { open_trades: PaperTrade[]; metrics: Record<string, any> };
}
```
Field names of nested types are exactly the dataclass field names in `backend/core/models.py`
(serialized with `to_jsonable`; `Zone` additionally carries `mid`; `analysis.orderflow.book_top` is stripped). Timestamps are epoch seconds.

**Price-space convention (single rule).** *Everything is in official BRTI space.* The price used for candles, indicators, zones, FVGs, liquidity/sweeps,
swings, structure, S/R, ATR/RSI/EMA, volatility, `plan_levels` targets/invalidations, `btc_target`, distance to strike, the fair value, the projections, the
scenario grid, signals and every exit check is the raw per-second BRTI print Kalshi delivers on `cfbenchmarks_value` (hub `brti_spot`), or candles built from it
(`hub.brti_candles`: 1 s candles are single values; 5 s/15 s/1 m/5 m/15 m aggregate them; no volume; no gap filling). There is no basis, no shift and no estimate.
- **Coinbase is flow-only.** Coinbase trades/book (`hub.candles`, `hub.btc_book`) supply volume, volume z-score, relative volume, CVD, aggressor side, L2 imbalance /
  walls and volume spikes. They are passed to the analyzer as `flow_candles` and only feed scores and confirmations; they never produce a price level.
  `liquidity.detect_sweeps` takes its volume confirmation from the flow candles aligned by bar start time. VWAP and volume-node zones are not computed.
- **Book walls (`levels.book_wall_mode`)**: `off` (default, the most exact option): walls are dropped from the level prices (they still feed the order-flow score).
  `mapped`: a wall at Coinbase price w becomes a zone at `w + (official - coinbase_mid)` using the live difference at that second.
- `btc.price` = the official print (null when unavailable); `btc.basis` is always 0; `strike_proxy == market.strike`. `Signal.btc_*_brti` equal the plain values.
- `analysis.*` is in BRTI prices and is drawn on the BRTI chart with no offset; on the Advanced Coinbase chart these overlays are hidden.
- `btc` fields: `price_source` (`brti_official|unavailable`), `official_available`, `official_unavailable_reason`, `brti_spot`, `brti_spot_official`, `brti_spot_ts`, `brti_spot_age_s`,
  `brti_avg60*` (cross-check only), `brti_source` (`kalshi_ws_raw|kalshi_live_data_avg60|none`), `coinbase_price`, `brti_mock`.
- New `market` fields: `settlement_avg_so_far` (+`_n`; mean of the official prints already inside the final window), `settlement_window_prints_expected`, `settlement_projected` (model mean), `settlement_official` (+`_source`: `expiration_value|official raw prints|official avg60`), `settlement_result`.
- New top-level: `warnings: string[]`, `last_settlement {ticker, close_ts, strike, value, source, official, result_calc, result_kalshi}`.
- `GET /api/candles?tf=&source=brti|coinbase` (default **`brti`**) returns `source`, `meta` and, for `brti`, `brti_avg60: [{time,value}]` (cross-check line). `meta`: `price_source`
  (`official_raw|unavailable`), `label`, `backfilled_from/to` (startup backfill from recorded `brti_spot` events; no shifted history). `source=coinbase` carries the label
  "Coinbase (not used for settlement)". The UI default is brti only; the Coinbase toggle is Advanced.
- `app.data_mode` defaults to `live`; the UI shows fixture data only with `?fixture`; mock mode writes to `data/btc_edge_mock.sqlite` / `data/raw_mock`.

**Exit priority (per policy trade).** Hard stop-loss; invalidation (BTC-level thesis stop in BRTI); breakeven stop after `btc_target` (only once btc_target latched; a trade that peaks without btc_target relies on the trail); trail/floor stop once the
trailing take-profit is armed (arms at max(`trail_arm_min_pct`, min(`trail_arm_pct`, `trail_arm_headroom_frac` x max net gain at a 0.99 sale)): ~+8.8% for a 0.78 entry, +25% for a 0.25 entry; the policy TP floor lift is capped the same way; `exits.trailing_*`, floor = breakeven then the policy TP bid; fixed TPs never sell while trailing is enabled); expiry buffer;
HOLD-to-settle (pauses trailing sales and soft exits). `reversal_decay` / `orderflow_flip` are suppressed while a trade is working (`exits.soft_exits_only_when_not_working`)
and `max_hold` never closes an armed trailing trade. `PaperTrade` records `working_latched_ts`, `working`, `breakeven_stop_bid`, `trailing`, `trailing_armed_ts`, `peak_bid`, `trail_bid`, `trail_floor_bid`.
Replay comparison: `--set exits.trailing_enabled=false --set exits.soft_exits_only_when_not_working=false --set exits.breakeven_stop_after_target=false` restores the old rules.

### 3.8 Engine loop (integration)
`backend/api/engine.py: Engine` owns hub, analyzer, `EwmaVolEstimator`, scanner, paper trader,
`SqliteStore` (optional), `RawEventRecorder` (optional) and the WebSocket broadcaster. `Engine.tick(now)` is **synchronous and network-free**
and is called by the live loop (`Engine.run`, every `engine_tick_ms` on the wall clock) and by the replay CLI (on a `SimClock`):

1. `hub.candles.on_time(now)`, `hub.tick(now)`; every unseen official print → `vol.update`; the official candles (`hub.brti_candles`) are built in the hub as prints arrive. The price of the tick is `hub.official_spot(now)`.
2. Market handling: on a ticker/strike change `scanner.on_market_change` (expires old signals); the settlement value of a closed market (official raw-print average) is cached per ticker and passed to `paper.on_tick`.
3. `data_ok` = hub feed health AND vol warmed up (30 one-second returns; mock/replay prime from existing 1 s candles) AND not in replay warm-up.
   `signals_enabled = data_ok and fair value computed`; otherwise `disabled_reasons` lists why and no signal is emitted.
4. `Analyzer.run(official candles, flow_candles = Coinbase candles, strike = floor_strike)` → `compute_fair_value` → per direction `contract_quote`, `plan_levels`, `project_contract`
   → scenario grid (official price ± `scenario_price_steps` × `scenario_step_atr` × ATR, plus the strike row) → `scanner.step` → `paper.on_signal / on_exit_alert / on_tick`.
5. Persist new/updated signals, exit alerts and paper trades (SQLite, when a store is attached) and broadcast `signal` / `exit_alert` / `paper_trade`,
   throttled `state`, and forming/closed `candle` messages (forming ≤ 4/s per timeframe).
Every exception inside a tick is caught and logged (rate-limited); the loop never dies. A tick exceeding the budget logs a warning.
`Engine.apply_config(partial)` validates with `Settings.merged`, updates scanner/analyzer/paper (vol estimator rebuilt if its parameters changed) and persists overrides.

Replay CLI (`python -m backend.paper_trading.replay --start ... --end ... [--data data/raw] [--set k.path=v] [--compare k.path=v]`) feeds recorded raw events
through `MarketDataHub.apply_raw_event` with a `SimClock`, ticking the **same** `Engine.tick` between events, and prints `compute_metrics`; `--compare`
prints a baseline-vs-variant table (indicator ablation). Raw events: live → `data/raw`, mock → `data/raw_mock`.
