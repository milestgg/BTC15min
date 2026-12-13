# BTC 15-min Signals

A local decision-support and **paper-trading** tool for Kalshi's 15-minute Bitcoin up/down markets (`KXBTC15M`).
It watches the official settlement price and the current Kalshi market, models the contract's fair value from the
exact settlement rule, scores liquidity-sweep / reversal setups, and tells you when a contract looks mispriced.
It **never places real orders**: there is no trading code, and it never asks for trading permissions.

> ## DISCLAIMER
> **Paper trading and research only. Not financial advice.**
> - There is **no proven edge**. The reversal and opportunity scores are heuristic confluence scores, not probabilities.
>   All thresholds in `config/settings.yaml` are starting hypotheses that were tuned on a very small amount of data and
>   have **not** been validated out of sample.
> - Backtests and paper results (a few hours of data) say nothing statistically reliable. Paper fills are only an approximation of real fills.
> - Trading prediction-market contracts can lose your entire stake. Use this software entirely at your own risk; there is no warranty.
> - You are responsible for following Kalshi's and Coinbase's terms of service and API terms. Data obtained through Kalshi's API
>   (including the CF Benchmarks BRTI values) is for your personal use; do not redistribute it, and do not scrape CF Benchmarks' website.

## Contents

1. [What it does](#what-it-does)
2. [Requirements](#requirements)
3. [Quick start (mock mode, no keys)](#quick-start-mock-mode-no-keys)
4. [Getting your own Kalshi API key](#getting-your-own-kalshi-api-key)
5. [Coinbase](#coinbase)
6. [Configure](#configure)
7. [Run live mode](#run-live-mode)
8. [Using the UI](#using-the-ui)
9. [Paper trading and exit policies](#paper-trading-and-exit-policies)
10. [Replay, backtest and re-simulation](#replay-backtest-and-re-simulation)
11. [Entry gates and the entry study](#entry-gates-and-the-entry-study)
12. [Tests](#tests)
13. [Project structure](#project-structure)
14. [Reference: price sources, settlement, pricing model](#reference-price-sources-settlement-pricing-model)
15. [Reference: strategy notes](#reference-strategy-notes)
16. [API reference](#api-reference)
17. [Troubleshooting](#troubleshooting)
18. [Known limitations](#known-limitations)
19. [License](#license)

## What it does

- Streams Coinbase BTC-USD trades and level-2 book (order flow only) and the Kalshi `KXBTC15M` market.
- Uses Kalshi's official CF Benchmarks **BRTI** price as "the price" (needs a Kalshi API key, see below), builds
  1s/5s/15s/1m/5m/15m candles, VWAP/EMA/RSI/ATR, support/resistance zones, fair value gaps, liquidity levels and sweeps,
  market structure (swings, BOS/CHoCH) and order flow (OBI, CVD, absorption).
- Prices UP (YES) and DOWN (NO) from a settlement model, compares to the executable Kalshi ask/bid net of fees, and projects the
  contract value if BTC reaches a technical target.
- Emits a signal only when every gate passes (data fresh, reversal score, opportunity score, undervaluation, net upside after fees,
  spread, risk/reward, time left, depth). Otherwise it shows **NO TRADE** and why.
- Paper-trades every signal against the real order book (delay, slippage, fees) under several exit rules and reports performance.
- Records raw events so any session can be replayed chronologically (and indicators ablated) offline.
- Web UI: a Simple view (one big WAIT / BUY / HOLDING / SELL NOW card) and an Advanced analyst dashboard.

## Requirements

- **Python 3.12** (the project is developed and tested on 3.12; dependencies in `requirements.txt`).
- **Node.js 20.19+ or newer** (developed on Node 24) with npm, to build the web UI. `npm test` runs TypeScript directly with
  `node --test`, which needs a Node version with TypeScript type stripping (22.18+ / 24).
- Developed and tested on **Windows 11 with PowerShell**. It is plain Python/Node and should also run on macOS/Linux, but that is untested.
  Bash equivalents are shown where they differ.
- Internet access for live mode (Coinbase and Kalshi public endpoints). Mock mode needs no network.

## Quick start (mock mode, no keys)

Mock mode generates **synthetic** BTC and Kalshi data (labelled `MOCK`, tickers `MOCK-...`), so every code path can be exercised without
network access or any credentials. It reads no keys: the credential loader returns empty values and the mock feeds never use them.

PowerShell:

```powershell
cd path\to\BTC15min
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements-dev.txt

cd frontend
npm install
npm run build        # type-checks and builds frontend\dist (served by the backend)
cd ..

python -m backend.main --mode mock
```

Bash equivalents: `source .venv/bin/activate` instead of `.\.venv\Scripts\Activate.ps1`, and `cd frontend && npm install && npm run build && cd ..`.
(`requirements.txt` alone is enough to run the app; `requirements-dev.txt` adds pytest.)

Open <http://127.0.0.1:8000>. The UI shows a MOCK DATA badge. Mock mode writes only to `data/btc_edge_mock.sqlite` and `data/raw_mock/`,
never to the live database or live recordings.

Qualifying signals are rare even in mock mode because the default gates are strict (see [Mock mode notes](#mock-mode-notes)).

## Getting your own Kalshi API key

Nothing in this repository contains a key; you need your own. In general terms:

1. Log in to your Kalshi account and open the account / profile settings.
2. Find the **API keys** section and create a new key.
3. Kalshi gives you a **Key ID** and a **private key** (a `.pem` file or a block of text). The private key is shown or downloaded **only once**; save it right away.
4. Store the `.pem` file **outside this repository** (for example in a `.kalshi` folder in your home directory). Never commit it.

The exact menu names may change; see Kalshi's API documentation at <https://docs.kalshi.com>.

Then put the Key ID and the path to the `.pem` into your `.env` (see [Configure](#configure)). Optional helper: `scripts/make_kalshi_pem.py`
reads the key from your clipboard (or a downloaded file with `--from-file`), writes a `.pem` to `~/.kalshi/` (outside the repo), and updates `.env.local`:

```powershell
python scripts\make_kalshi_pem.py --key-id
```

The key is only used to sign the Kalshi WebSocket handshake. It is never sent to the frontend, and the app never calls trading endpoints.

**What needs the key and what does not**

| Feature | Without a key | With a key |
|---|---|---|
| Kalshi order book / trades | Public REST polling (about 1 s) | Authenticated WebSocket (`orderbook_delta`, `ticker`, `trade`), lower latency |
| Kalshi rolling 60 s BRTI average (`live_data`) | Public REST, works | Same |
| **Official raw per-second BRTI** (`cfbenchmarks_value` WebSocket channel) | Not available | Available |
| Signals and the BUY / SELL NOW card | **Disabled** with the reason "Official BRTI price unavailable" | Enabled |
| Candles, fair value, chart | Chart is empty / not driven by official prices | Built from the official per-second prints |

So live mode without a key runs and shows the market, but produces no signals, because the app refuses to substitute a Coinbase price for the official one.
Mock mode needs no key and has its own synthetic official price.

If the WebSocket handshake is rejected (401/403, e.g. a revoked key) the app logs one clear error, keeps polling the public REST data, and retries with backoff up to 5 minutes.
Set `kalshi.use_websocket_if_credentials: false` to disable the WebSocket entirely. The authenticated WebSocket path is implemented from Kalshi's documentation and
unit-tested on documented message shapes; treat it as lightly tested.

## Coinbase

The Coinbase market-data feed (public Advanced Trade WebSocket `wss://advanced-trade-ws.coinbase.com`, plus public REST candles) **needs no API key**. The code sends no
credentials to Coinbase. `COINBASE_API_KEY` is read by the config loader but currently unused; leave it empty. Coinbase data is used for order flow only (volume, CVD,
aggressor side, book imbalance), never as a price for decisions.

## Configure

1. Copy the example environment file and edit it:

   ```powershell
   Copy-Item .env.example .env
   ```

   Bash: `cp .env.example .env`. The app reads `.env.local` first, then `.env`; real environment variables override both. `.env*` files are git-ignored (only `.env.example` is tracked).

   | Variable | Purpose |
   |---|---|
   | `KALSHI_API_KEY_ID` | Your Kalshi API Key ID |
   | `KALSHI_PRIVATE_KEY_PATH` | Path to your private key `.pem` (keep it outside the repo) |
   | `KALSHI_PRIVATE_KEY` | Alternative: the key inline (PEM text with `\n` escapes, or bare base64 PKCS#8). RSA and Ed25519 are auto-detected |
   | `DATA_MODE` | `mock` or `live`; overrides `app.data_mode` (the `--mode` flag overrides both) |
   | `BTC_EDGE_PORT` | HTTP port (default 8000) |
   | `LOG_LEVEL` | Logging level (default INFO) |
   | `BTC_EDGE_CONFIG` | Path to an alternative settings YAML |
   | `KALSHI_REST_URL`, `KALSHI_WS_URL` | Endpoint overrides (defaults are Kalshi production) |
   | `COINBASE_API_KEY` | Read but unused; Coinbase public data needs no key |

2. Tune behaviour in `config/settings.yaml`. Every key is optional; defaults live in `backend/core/config.py`. Commonly changed keys:

   | Setting | Meaning |
   |---|---|
   | `app.data_mode`, `app.host`, `app.port` | live or mock, bind address, port |
   | `paper.dollars_per_trade` (with `paper.sizing_mode: dollars`) | Paper stake per trade in dollars; the largest whole number of contracts that fits (entry fee included) is bought |
   | `paper.sizing_mode: contracts`, `paper.quantity` | Fixed contract count instead |
   | `scanner.min_reversal_score`, `scanner.min_opportunity_score` | Score floors |
   | `scanner.min_undervaluation(_pct)`, `scanner.min_net_upside(_pct)`, `scanner.min_risk_reward` | Value gates (cents OR percent for the paired ones) |
   | `scanner.min_entry_price`, `scanner.max_entry_price`, `scanner.max_spread` | Entry price band and spread cap |
   | `scanner.min_time_remaining_s`, `scanner.max_hold_s`, `scanner.signal_cooldown_s` | Timing |
   | `scanner.contract_momentum_s`, `scanner.btc_momentum_s` | Entry-timing gates (0 = off) |
   | `exits.take_profit_pct`, `exits.stop_loss_pct`, `exits.stop_loss_enabled` | Net-of-fees take-profit and the hard stop-loss (keep a stop on: a trade should never be able to lose the whole stake) |
   | `exits.trailing_*`, `exits.hold_*` | Trailing take-profit and hold-to-settlement |
   | `paper.exit_policies`, `paper.primary_policy` | Exit rules compared side by side |
   | `alerts.desktop`, `alerts.audio` | Default alert behaviour in the UI |

   Edits made in the UI Settings drawer or via `PUT /api/config` are validated, applied live and stored in SQLite (`data/btc_edge.sqlite`, table `config_overrides`);
   they are re-applied on the next start and **win over the YAML**. Sections `app`, `candles`, `coinbase` and `kalshi` need a restart to fully take effect.
   To reset overrides, delete the database or `PUT` the defaults back.

3. **Profiles.** `config/profiles/*.yaml` are partial settings files used to compare whole configurations in replay (`--profile`). Included:
   `current.yaml` (the live settings as-is), `pre_filters.yaml` (looser settings from before the entry-timing gates existed), `low_frequency.yaml`, `moderate.yaml`
   and `high_frequency.yaml` (progressively looser entry gates). Each is merged over `config/settings.yaml`; an optional `label:` key names it in the output.

The shipped defaults were tuned on a small amount of recorded data and are **not validated**. Treat them as a starting point for your own research.

## Run live mode

```powershell
.\.venv\Scripts\Activate.ps1
python -m backend.main --mode live
```

Command-line flags (`python -m backend.main`):

| Flag | Meaning |
|---|---|
| `--mode mock|live` | Data mode (default: `app.data_mode` in `config/settings.yaml`, which is `live`) |
| `--port N` | HTTP port (default 8000) |
| `--host H` | Bind address (default 127.0.0.1) |
| `--config PATH` | Alternative settings YAML |

Open <http://127.0.0.1:8000>. The startup log says `kalshi feed: WebSocket (credentials present)` or `REST polling (no credentials)`.

**Building the frontend.** The backend serves `frontend/dist` if it exists:

```powershell
cd frontend
npm install
npm run build
```

**Frontend dev server (hot reload).** With the backend running on port 8000: `cd frontend; npm run dev`, then open <http://localhost:5173>
(Vite proxies `/api` and `/ws` to `127.0.0.1:8000`). Bash: `cd frontend && npm run dev`.

Live mode records raw events as Parquet under `data/raw/` (set `app.record_raw_events: false` to disable) and stores signals, alerts, paper trades and config overrides in `data/btc_edge.sqlite`.
The `data/` folders are created automatically.

## Using the UI

The header has a **Simple | Advanced** toggle (remembered in your browser).

**Simple view** is for glancing:

- BTC price vs the strike (with a "$80 below strike" chip), a countdown to close, and one status pill (Live / Delayed / Data problem).
- A clean candle chart: strike line, green/red target and stop lines only while a trade idea is active, optional "Key levels".
- One big **"What to do now"** card with exactly one state at a time:
  - **WAIT**: no trade right now, with the plain-English reason.
  - **BUY**: e.g. "BUY UP at 24c" with take-profit and get-out prices.
  - **HOLDING**: you have an open paper position; the card tracks it.
  - **SELL NOW**: a red/amber alert to close the position.
- **Alerts toggle** on the card ("Sound + desktop alerts"): plays different beeps for BUY and SELL NOW and shows a desktop notification (the browser asks for notification permission).
- Two UP / DOWN contract cards (buy price, fair value, cheap/expensive, score) and a one-line paper-trading summary.

**Advanced view** is the full analyst dashboard: all chart overlays, reversal breakdown, scenario grid, scanner and contract panels, paper trading tables
(including the exit-rule comparison), signal history and the Settings drawer. "See all" in Simple opens Advanced on the signal history tab.

**Preview without a backend (fixtures).** Add `?fixture=<name>` to the URL (dev server or the served build) to render built-in sample data, clearly labelled SAMPLE DATA:

| URL | Shows |
|---|---|
| `?fixture=wait` | WAIT state (no signal) |
| `?fixture=buy` | A fresh BUY signal |
| `?fixture=holding` | An open position being held (profit-riding active) |
| `?fixture=sellnow` | A SELL NOW alert |

`?fixture=1` shows an older active signal; `?fixture=hold` a signal holding to settlement. Example: <http://localhost:5173/?fixture=buy>.

## Paper trading and exit policies

Each signal creates a paper trade: it fills after `paper.execution_delay_ms` by walking the Kalshi ask book (it aborts if the ask moved more than `max_entry_slippage`),
exits at the bid when an exit alert fires or the hold limit is reached, or settles at expiry on the official settlement average. Fees are included. Metrics
(win rate, P&L, profit factor, max drawdown, MFE/MAE, by setup type and by opportunity-score bucket) are in the Advanced Paper tab and `/api/paper/metrics`.

**Position sizing.** With `paper.sizing_mode: dollars` and `paper.dollars_per_trade` (default 5.0), each trade buys the largest whole number of contracts N >= 1 whose
total entry cost, including the Kalshi entry fee of one N-contract order, fits the budget (the ask book is walked within `max_entry_slippage`). Examples at $5: 6c -> 78 contracts,
36c -> 13, 76c -> 6, 99c -> 5. If even one contract costs more than the budget it buys one. `sizing_mode: contracts` restores a fixed size (`paper.quantity`, `scanner.contracts_per_trade`).
Metrics add `avg_stake` and `return_on_stake`; `net_pnl` stays in dollars.

**Exit-rule comparison.** Each signal opens one paper trade per rule in `paper.exit_policies` (same signal, same entry fill, same live book). The defaults sell all at +40% / +60% / +80%
net of fees, or sell half at +40% and run the rest to +80% with a breakeven stop (`trim40_run80`). Defensive scanner exits (invalidation, reversal_decay, orderflow_flip,
max_hold, expiry) close every rule's trade; profit-type alerts do not. `/api/paper/metrics` reports the primary policy (`paper.primary_policy`) plus `by_policy`;
`/api/paper/compare` and the Advanced > Paper trading table show net P&L, win rate, drawdown and how often trades peaked at +40/60/80/100%.

**Hard stop-loss.** Every trade has a hard stop (`exits.stop_loss_pct`, default 50%, 0 < pct < 1): the stop price is the highest tick at which the net loss after round-trip fees reaches
that share of entry cost, so a trade should not lose the whole stake. It applies to all exit policies and replay profiles and also fires when there are no bids for `exits.stop_no_bid_s`
seconds. A stop cannot guarantee the fill price on gaps or empty books; paper fills walk the real bid side so slippage shows up in the results.

**Working positions, breakeven stop and trailing take-profit** (`exits:` in `config/settings.yaml`):

- `soft_exits_only_when_not_working` (true): `reversal_decay` / `orderflow_flip` only say the entry setup faded, so they are suppressed while a trade is working (BTC reached
  `btc_target` since entry, or the bid already nets >= 0 after fees). `max_hold_extend_when_working_s` extends max hold once for a working trade.
- `breakeven_stop_after_target` (true): after `btc_target` is reached each policy trade sells (`breakeven_stop`) if the bid falls back to breakeven.
- `trailing_enabled` (true): the trail arms once net P&L after fees reaches the effective arm level `max(trail_arm_min_pct, min(trail_arm_pct, trail_arm_headroom_frac x best achievable net gain))`.
  Fixed `tp_pct` levels never sell by themselves; they only lift the trail floor. The trail is `max(floor, peak - max(25% of (peak - entry), 5 ticks or the spread))`; the app
  sells after `trail_confirm_s` at/below it. Once armed only the trail/floor, hard stop-loss, invalidation, breakeven stop, expiry buffer and hold-to-settle can close the trade.
  To compare with the old behaviour in replay: `--set exits.trailing_enabled=false --set exits.soft_exits_only_when_not_working=false --set exits.breakeven_stop_after_target=false`.

**Hold to settlement** (`exits.hold_*`, default on). When the settlement model is confident a held contract will finish in the money, the app stops selling it and lets it settle at $1.
Confidence is the lowest probability across the volatility band for the contract's side (`hold_use_band_low`), with hysteresis: enter HOLD at `hold_enter_prob` (0.90), leave below
`hold_exit_prob` (0.75), and only while a bid above the stop exists. In HOLD mode the take-profit, signal exits, `max_hold` and expiry buffer are suppressed; trim legs still sell, and the
hard stop-loss stays on whenever bids exist. **Risk:** holding can lose the whole stake if BTC crosses back in the last seconds after the bids vanish. Compare with
`--set exits.hold_to_settle_enabled=false` in replay.

## Replay, backtest and re-simulation

Raw Coinbase/Kalshi events are recorded to `data/raw/` (live) or `data/raw_mock/` (mock) as Parquet. Replay them through the same engine with a simulated clock (times are UTC).
Replay needs recorded data, so run live mode (with a Kalshi key) for a while first, or try mock mode with `--data data/raw_mock`.

```powershell
python -m backend.paper_trading.replay --start 2025-01-01T00:00:00 --end 2025-01-01T06:00:00 --data data/raw
python -m backend.paper_trading.replay --start ... --end ... --set scanner.min_reversal_score=65
# indicator ablation: baseline plus each variant, side by side
python -m backend.paper_trading.replay --start ... --end ... `
    --compare reversal.enabled.fvg=false --compare reversal.enabled.sweep=false
```

(Replace the dates with a period you actually recorded. Bash: use `\` instead of the backtick for line continuation.)

| Replay flag | Meaning |
|---|---|
| `--start`, `--end` (required) | ISO-8601 (UTC if naive) or epoch seconds |
| `--data DIR` | Raw event directory (default `data/raw`; mock: `data/raw_mock`) |
| `--set K.PATH=V` | Override a setting (YAML/JSON values; repeatable) |
| `--compare K.PATH=V` | Extra variant vs the baseline (repeatable) |
| `--profile PATH.yaml` | Compare whole config profiles; one table with rows = profile x exit policy (repeatable) |
| `--json-out PATH` | Save the comparison table as JSON |
| `--warmup S` | Seconds of events before `--start` used only to warm up indicators (default 300); signals in this period are ignored |
| `--db FILE` | Also persist the baseline run to this SQLite file (default: in memory, never touches the live DB) |
| `--config PATH` | Settings YAML (default `config/settings.yaml`) |
| `--json`, `--list-trades`, `--log-level` | Output options |

Example comparing profiles:

```powershell
python -m backend.paper_trading.replay --start ... --end ... `
    --profile config/profiles/low_frequency.yaml --profile config/profiles/high_frequency.yaml
```

Every run also prints a **diagnostics** block per profile (events by kind, data_ok %, top failure reasons, per-side score percentiles, per-gate fail %, ticks where all gates passed),
to tell a genuine zero-signal result from a data problem. Replay uses only recorded events (nothing is generated) and the recordings are throttled (BTC book 1/s, Kalshi book <= 4/s),
so it is faithful but not tick-perfect. Evaluate chronologically and out of sample: do not tune thresholds on the same period you report.

**Re-simulating stored signals.** `python -m backend.paper_trading.resimulate --db PATH --data data/raw [--since ISO] [--dry-run] [--warmup-s S] [--config PATH]` replays the recorded events
around each stored signal with the CURRENT settings (sizing, exit policies, stop-loss, hold-to-settle) and, in one transaction per signal, replaces its paper trades. It does not re-run the
entry gates. Stop the app and back up the database before pointing it at the live file; `--dry-run` prints old vs new and changes nothing.

## Entry gates and the entry study

"Better entries" are plain threshold gates in `scanner.*` (see `config/settings.yaml` and [`docs/ENTRY_STUDY.md`](docs/ENTRY_STUDY.md)). Besides the original gates (reversal / opportunity score,
undervaluation, net upside, spread, risk/reward, time left, price band, depth) the scanner has optional **entry-timing gates**: the contract's bid must not be falling over the last
`contract_momentum_s` seconds ("buy the turn, not the knife"), the official BRTI must not have moved against the trade over the last `btc_momentum_s` seconds, and (off by default)
order-flow alignment, a confirmed reversal, a robust fair-value edge (`require_fv_low_above_ask`), a minimum distance to the invalidation level and a maximum time-left window.
Failed gates show in the contract panel and in the NO TRADE reasons, and every gate is editable in the Settings drawer.
`config/profiles/pre_filters.yaml` restores the settings from before the entry-timing gates for replay comparisons.

**Re-running the study.** It replays your recorded events once, samples a candidate entry for both sides every few seconds regardless of the gates, trades each with the current exit rules, and tests
simple filters in-sample and out-of-sample (about 5 minutes per 3 hours of data):

```powershell
python -m backend.research.entry_study --data data/raw --start 2025-01-01T16:25:00 --end 2025-01-01T19:15:00 `
    --out data/research/entry_study --sample-s 5 [--split 2025-01-01T18:30:00] [--reuse]
```

`--reuse` skips the replay and only redoes the analysis from `candidates.parquet`. Other flags: `--warmup`, `--config`, `--set`, `--log-level`. The default split puts the first ~60% of the 15-minute
windows in-sample. Candidates inside one window are correlated, so the number of windows is the real sample size: a few windows cannot prove any filter.

## Tests

```powershell
.\.venv\Scripts\python -m pytest tests     # backend (Bash: .venv/bin/python -m pytest tests)
cd frontend; npm test                       # Simple-view state logic (node --test)
cd frontend; npm run build                  # also type-checks (tsc --noEmit)
```

## Project structure

```
BTC15min/
  backend/
    main.py              CLI entry point (python -m backend.main)
    api/                 Engine (per-tick pipeline) and FastAPI app (REST + WebSocket + static UI)
    core/                config (settings + secrets loading), models, clock, logging
    ingestion/           Coinbase/Kalshi feeds, BRTI feed, order books, candles, market discovery, mock generators, MarketDataHub
    indicators/          basic indicators, FVG, levels, liquidity, order flow
    market_structure/    swings, BOS/CHoCH
    reversal_engine/     reversal confluence score
    pricing/             volatility, settlement fair value, fees, execution/sizing, projections
    opportunity_scanner/ targets, entry gates, signals, exit alerts
    paper_trading/       simulator, metrics, replay, resimulate
    research/            entry study
    storage/             SQLite store and Parquet raw-event recorder
  config/
    settings.yaml        central configuration
    profiles/            partial settings files for replay comparisons
  frontend/              Vite + React + TypeScript UI (built to frontend/dist)
  docs/                  ARCHITECTURE.md, ENTRY_STUDY.md
  scripts/               make_kalshi_pem.py (store your Kalshi key outside the repo)
  tests/                 pytest suite
  data/                  created at runtime (recordings, SQLite, logs); git-ignored
```

`backend/api/engine.py` runs one synchronous, network-free pipeline per tick (default every 500 ms): candles -> 1 Hz reference sample / volatility -> data health -> `Analyzer.run` ->
`compute_fair_value` -> quotes + projections + scenario grid -> `OpportunityScanner.step` -> `PaperTrader.on_tick` -> persist -> broadcast. The same method drives live trading and replay (with a simulated clock).
Analysis, pricing, scanner and paper code never read the wall clock, so replays are reproducible and cannot look ahead. See [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) for module contracts.

```
Coinbase WS/REST ─┐                                   ┌─ FastAPI REST + WS  ─ React UI (frontend/)
Kalshi REST/WS   ─┼─> MarketDataHub ─> Engine tick ───┤
Mock generators  ─┘   (backend/ingestion)   │          └─ SQLite (signals, alerts, paper trades, config)
                                            │ Parquet raw-event recorder (data/raw) ─> replay CLI
   Analyzer (indicators, structure, reversal score)  ─┐
   Pricing (vol, official-BRTI fair value, projections) ─┼─> OpportunityScanner ─> PaperTrader
```

## Reference: price sources, settlement, pricing model

### Settlement and the official BRTI

Kalshi `KXBTC15M` resolves **YES (UP)** iff the simple average of the 60 one-second prints of the CF Benchmarks **BRTI** index before close is **>=** `floor_strike`
(the same 60 s BRTI average before open). The final value is rounded to 2 decimals. Everything the dashboard shows as "the price" is therefore **BRTI**, not Coinbase.
Coinbase is only used where an official source does not exist: order flow, volume and order book.

| Source | Auth | What it is |
|---|---|---|
| **A. Kalshi REST `GET /trade-api/v2/live_data/events/{event_ticker}`** | none (public) | `details.timeseries = [{t: unix_ms, v}]`, 3601 points one second apart for the last hour. Each `v` is the **rolling 60 s average of BRTI** ending at `t`. Newest point is about 1-3 s old when polled. |
| **B. Kalshi WebSocket channel `cfbenchmarks_value`** (`index_ids: ["BRTI"]`) | Kalshi API key | The **raw per-second BRTI value** as a CF Benchmarks JSON frame, about 1 s latency. |

Checked against settled markets, the live_data value at `close - 1 s` equals the market's `expiration_value` to the cent, and the value at `open - 1 s` equals `floor_strike`.
There is no other free/public BRTI feed.

Every decision uses the live official print (`backend/ingestion/brti_feed.py`, hub field `brti_source`):

1. `kalshi_ws_raw`: the raw 1 s print from the `cfbenchmarks_value` channel (needs a Kalshi key). The ONLY price used for candles, levels, sweeps, swings, structure, zones, FVGs, ATR/RSI/EMA,
   volatility, targets, invalidation, distance to strike, fair value, exit checks and the chart. It must be fresher than `kalshi.official_spot_max_age_s` (3 s).
2. `kalshi_live_data_avg60`: Kalshi's rolling 60 s average polled over REST. A **cross-check** only (settlement verification, last-resort settlement value); drawn as a white line on the chart.
3. `none`.

**No fallbacks.** If the raw print is missing, stale (> 3 s) or not from the official WebSocket, signals are disabled with the reason **"Official BRTI price unavailable"** (in `/api/state` as
`btc.official_available = false` and in `data_reasons`). The Coinbase mid is never substituted.

**Settlement.** Fair value starts from the live official spot. Settlement is the simple average of the 60 official per-second prints stamped `close-59 .. close`; the part already observed comes from the
recorded raw prints (forward-filled up to 30 s, coverage >= `pricing.window_min_coverage`). After close the value is checked against Kalshi's `expiration_value` / `result` (a `RECONCILED` note on the paper
trade if it ever differs). Everything is in official BRTI terms; there is no basis and no price shift (`btc.basis` is always 0, kept for client compatibility).

**Chart price source.** The chart shows **Official BRTI** candles by default, built from the official raw 1 s prints (a 1 s candle is a single value; no volume). On startup the app backfills from recorded
`brti_spot` events in `data/raw` (read-only); gaps stay gaps. An **Advanced: Coinbase (not used for settlement)** toggle shows exchange candles with volume for reference.

### Pricing model (brief)

Reference price follows an arithmetic Brownian motion with `sigma_abs = ref * sigma_log` per second, where `sigma_log` is an EWMA estimate of 1 Hz log-return variance (half-life `pricing.vol_halflife_s`).
With `tau` seconds to close and a 60-sample window:

- Before the window (`tau > 60`): the average is normal with mean `ref` and variance `sigma_abs^2 * [ (tau-60) + (n+1)(2n+1)/(6n) ]` (+ `pricing.official_extra_sd^2`, 0 by default).
- Inside the window with `m` samples observed (sum `S`) and `k = n - m` left: mean `(S + k*ref)/n`, variance `sigma_abs^2 * k(k+1)(2k+1)/(6 n^2)`.
- `P(UP) = 1 - Phi((K - mean)/sd)`; `P(DOWN) = 1 - P(UP)`. A band is computed with `vol_multipliers`; delta and theta by finite differences.
- No indicator ever adjusts this probability. Technical analysis only chooses *targets* and *invalidation* levels; the projection re-prices the contract at the target after a horizon and subtracts half-spread and slippage.
- Entry is at the executable **ask**, exit at the **bid**, with the Kalshi quadratic fee `ceil_to_cent(0.07 * C * P * (1-P))` per order (see Known limitations).

## Reference: strategy notes

**Percentage gates and fee drag on cheap contracts.** Cheap contracts (3-10c) are judged in **percent**, not only cents: a 6c contract needs 3c of undervaluation to pass an absolute 3c gate (50%).
The undervaluation and net-upside gates therefore pass if **either** the cents threshold **or** the percent threshold is met (`scanner.min_undervaluation_pct`, `min_net_upside_pct`). The realistic exit is the
take-profit price (`exits.take_profit_pct`, default +40% **net** of round-trip fees). Keep `min_net_upside_pct <= take_profit_pct`. Fees weigh heavily on cheap contracts: buying 10 at 6.0c costs 4c in fees and
selling at 9.7c another 7c, so the 9.7c target (not 8.4c) is what nets +40%.

## API reference

| Endpoint | Description |
|---|---|
| `GET /api/health` | `{status, mode, ts, signals_enabled, disabled_reasons, feeds[], tick_count, tick_errors, tick_overruns}` |
| `GET /api/state` | full `StateSnapshot` (see `docs/ARCHITECTURE.md` 3.7) |
| `GET /api/candles?tf=60&limit=500` | `{tf, candles[], overlays:{vwap,ema9,ema21}}`; `tf` in 1, 5, 15, 60, 300, 900 |
| `GET /api/config`, `PUT /api/config` | settings JSON (no secrets); PUT takes a partial nested object, returns the full settings, or `422 {detail:[{loc,msg,type}]}` |
| `GET /api/signals?limit=200`, `GET /api/exit_alerts?limit=200` | newest first |
| `GET /api/paper/trades[?policy=]`, `GET /api/paper/metrics`, `GET /api/paper/compare` | paper trades (one per signal per exit rule) / primary-policy metrics + `by_policy` / per-rule comparison rows |
| `POST /api/scenario` | body `{btc_price, horizon_s}` where `btc_price` is the **Coinbase** price -> `{up_value, down_value, up_low, up_high, mean, sd, tau_after_s, ...}` |
| `WS /ws` | pushes `{"type":"state"|"candle"|"signal"|"exit_alert"|"paper_trade", ...}` |

## Troubleshooting

- **"Address already in use" / port 8000 busy**: the app is probably already running; open <http://127.0.0.1:8000>. Otherwise pick another port with `--port 8001` or `BTC_EDGE_PORT`.
- **Blank UI / 404 at `/`**: run `npm run build` in `frontend/` (the backend serves `frontend/dist` only if it exists).
- **"SIGNALS DISABLED" banner**: a feed is stale/invalid, the strike is missing, the market is closed, or volatility is still warming up (about 30 s after a live start). The reasons are listed.
- **"Official BRTI price unavailable"**: the raw official price is missing or older than 3 s. Without Kalshi credentials it is never available. Check `KALSHI_API_KEY_ID` and `KALSHI_PRIVATE_KEY_PATH`.
- **Credentials missing / ignored**: the startup log says `REST polling (no credentials)`. Check the variable names in `.env`, that the `.pem` path exists (a log warning says
  `KALSHI_PRIVATE_KEY_PATH does not point to an existing file`), and that you did not leave the placeholder values from `.env.example`.
- **WebSocket 401/403**: the key was revoked or the Key ID and private key do not belong together. Create a new key and update `.env`.
- **Kalshi book stale in live mode**: the REST poller is rate limited or blocked; check the log, increase `kalshi.rest_poll_orderbook_s`, or add credentials for the WebSocket.
- **`tick took N ms` warnings**: the machine cannot keep up with `engine_tick_ms`; raise it in `config/settings.yaml`.
- **Settings change by themselves / YAML edit has no effect**: UI/API overrides stored in SQLite win over the YAML (see Configure).
- **`npm test` fails to run TypeScript**: use a Node version with TypeScript type stripping (22.18+ or 24).

### Mock mode notes

The mock generator periodically stages textbook stop-run reversals and briefly stale Kalshi quotes, but the default gates are strict, so qualifying signals are rare. To see the signal and paper-trading path in a
demo, relax thresholds at runtime (Settings drawer or `PUT /api/config`, for example `{"scanner": {"min_reversal_score": 10, "min_opportunity_score": 10}}`) and put them back afterwards: overrides persist across restarts
(in the mock database).

## Known limitations

- **The official raw BRTI needs a Kalshi API key**: without it signals are disabled; there is no estimate. Recorded prints can have gaps (reconnects); gaps stay gaps, and a gap inside the final settlement window disables signals for that market.
- **Settlement rounding**: Kalshi rounds the settlement value to 2 decimals; not modelled.
- **Coinbase is flow-only**: volume, CVD, aggressor and order-book walls feed scores and confirmations. By default book walls are not turned into price levels (`levels.book_wall_mode: off`).
- **Fee schedule**: the quadratic fee coefficients (0.07 taker / 0.0175 maker, cent rounding) come from public documentation and must be verified against Kalshi's current fee schedule before you trust net-edge numbers.
- **Kalshi WebSocket** is implemented per the docs and lightly tested; REST polling is the better-exercised path (about 1 s book latency).
- **Fast-timeframe history in live mode**: official BRTI candles are backfilled at startup from recorded `brti_spot` events (up to 24 h); on a fresh install with no recordings the fast-timeframe indicators need minutes of live prints to fill.
- **Order-flow state is recomputed from the recent-trades window**; displayed liquidity can be spoofed and is noisy.
- **Paper fills are optimistic in some ways** (no queue position, no market impact, fixed delay) and pessimistic in others (exits at the bid). Backtests of a few hours say nothing statistically reliable.
- **Single market at a time**; no portfolio risk model; tested on Windows only.

## License

Add a LICENSE file before publishing. Until then no license is granted.
