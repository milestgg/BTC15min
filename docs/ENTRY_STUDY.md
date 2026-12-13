# Entry study: method guide

The entry study answers one question offline: **if the engine had entered every plausible candidate in a recorded period, which simple entry rules would have separated winners from losers?**
It is a research tool. It never changes the engine; statistics are used only to choose thresholds, and the engine itself stays transparent rules and thresholds (no ML).

Run it on your own recordings in `data/raw`. Results depend entirely on your data, so none are included here. Keep your own write-ups under `data/` (gitignored).

## 1. What it does

1. **Replay.** Recorded raw events are replayed in time order through the same tick logic as live trading and `backend.paper_trading.replay` (official BRTI price space, no look-ahead). A `CandidateCollector` hooks into the replay (`on_tick`) and does not alter the engine.
2. **Candidates.** Every `--sample-s` seconds, for each side (UP/DOWN) with a valid quote and fair value, a candidate entry is created. No entry gate is applied except basic sanity (ask inside the allowed band, spread <= `scanner.max_spread`, time left >= `scanner.min_time_remaining_s`, at least one contract affordable). The engine's own gates are evaluated and stored (`pass_live_gates`, `fail_gates`) but are not used to drop candidates. Entry-timing gates are forced off during the study.
3. **Features at entry.** Scores and their components, valuation, fair-value range, quote and depth, time left, distance to strike in ATR, volatility, order flow, contract and BTC momentum, structure events, sweeps, and distances to invalidation and target. The feature code is shared with the live gates (`backend/opportunity_scanner/entry_features.py`), so a rule validated offline is computed identically when trading.
4. **Outcome.** Each candidate is traded to its end by a private `PaperTrader` with the primary exit policy and the current exit rules (sizing, execution delay, fees, book walking, trailing take-profit, stops, invalidation, hold-to-settle, expiry). Candidates are independent of each other (no capital or one-position limit).
5. **De-duplication.** Neighbouring candidates (every few seconds) are highly correlated. To estimate what the scanner would really have done, selected candidates are de-duplicated with the scanner's own rules: one open signal per market and side, the signal cooldown, one side per step.
6. **Filter search.** Single filters (coarse round thresholds) and small combinations of filters are evaluated, in-sample first and then out-of-sample.

## 2. How to run

```powershell
python -m backend.research.entry_study --data data/raw --start 2026-01-01T10:00:00 --end 2026-01-01T13:00:00 --out data/research/entry_study --sample-s 5
```

Flags (from `backend/research/entry_study.py`):

| flag | meaning |
|---|---|
| `--data` | directory of raw recordings (default `data/raw`) |
| `--start`, `--end` | required; ISO-8601 (UTC if no zone is given) or epoch seconds; `--end` must be after `--start` |
| `--out` | required; output directory |
| `--sample-s` | seconds between candidate samples (default 5) |
| `--split` | ISO time: candidates before it are in-sample, after it are held out. Default: the point about 60% through the data, snapped to a market-window boundary |
| `--warmup` | seconds of data replayed before `--start` to warm up indicators (default 300) |
| `--config` | settings YAML to use (default `config/settings.yaml`) |
| `--set K.PATH=V` | override a setting for this run; may be repeated |
| `--reuse` | skip the replay if `OUT/candidates.parquet` exists and only redo the analysis (useful when changing `--split`) |
| `--log-level` | logging level (default `WARNING`) |

Runtime grows with the amount of data; start with a few hours. The process exits with code 2 if no candidates are found in the given range.

## 3. Output files

All files are written to `--out`.

| file | contents |
|---|---|
| `candidates.parquet` | one row per candidate (all features and outcomes). Written when `pyarrow` is available |
| `candidates.csv` | the same rows as CSV (always written) |
| `run_info.json` | run metadata: start, end, sample interval, data directory, collection counts |
| `summary.md` | the human-readable report (also printed to stdout) |
| `summary.json` | the same report in machine-readable form |

### Candidate columns

* Identity and timing: market, side, time of entry, time left.
* Scores: reversal score and each factor's points (`rev_*`), penalties, opportunity score and its components (`comp_*`).
* Valuation: undervaluation in cents and percent, fair-value centre/low/high, `fv_low_gap_c`, net upside, downside, risk/reward.
* Quote: ask, bid, spread, depth.
* Position relative to strike: distance in ATR, signed so that positive means this side is currently winning; ATR in bps; realized vol; vol regime.
* Order flow signed toward the side: `cvd_signed`, `obi_signed`, `aggr_signed`.
* Momentum: change of this side's bid and mid over 5/15/30 s (cents); official BRTI move in the trade direction over 5/15/30/60 s (USD and ATR).
* Structure: `setup_type`, newest CHoCH/BOS in the direction (`struct_event`, age), same-direction sweep (status, age, quality), `off_extreme_atr`, `inv_dist_atr`, `target_dist_atr`.
* Gate bookkeeping: `pass_live_gates`, `fail_gates`.
* Outcome: filled or not, net P&L, return on stake (`pnl / stake`, stake = entry fills + entry fee), exit reason, hold time, peak gain, and a diagnostic label for whether net +25% was reached before net -25% within 180 s.

### Report table columns

| column | meaning |
|---|---|
| `cand` | number of selected candidates (all of them, largest sample) |
| `cand ret` | mean return on stake over all selected candidates |
| `90% CI` | 90% cluster-bootstrap interval for `cand ret` (see section 4) |
| `trades` | number of de-duplicated trades the scanner would have taken |
| `/h` | de-duplicated trades per hour |
| `win%` | share of de-duplicated trades with positive net P&L |
| `trade ret` | mean return on stake over de-duplicated trades |
| `P&L $` | total net P&L of de-duplicated trades |
| `PF` | profit factor: gross profit divided by gross loss |
| `+25%b4-25%` | share of candidates that touched +25% net before -25% net within 180 s |
| `win+/win` | share of market windows with a positive result |

The report also contains a baseline (all candidates, no gates), exit-reason breakdown, single-filter table, Spearman rank correlations of each raw feature with the return (per half), the best combinations found in-sample and how they did out-of-sample, and a per-window table.

## 4. Reading the statistics

**The unit of independence is the market window.** Candidates inside one window share a single BTC path, so thousands of candidates can still be only a handful of independent observations. Always look at the number of windows, not just the number of candidates.

**Cluster bootstrap.** Confidence intervals resample whole market windows (with replacement), recompute the mean return each time, and report the 5th to 95th percentile. Because whole windows are resampled, the interval reflects window-to-window luck. A `-` means there were too few windows (fewer than 3) to compute one. Wide intervals that straddle zero mean the data cannot tell the rule from noise.

**In-sample vs out-of-sample.**
* In-sample (IS) windows, before `--split`, are used to search and rank rules. Combinations are ranked by the lower end of the in-sample interval so that lucky small samples do not win, with at most one rule per family and a small cap on rule count.
* Out-of-sample (OOS) windows, after `--split`, are held out and only shown after the rules are chosen. They are the honest check.
* A rule is interesting only if its sign and rough size agree in both halves and there is a mechanical reason for it. A rule that is great IS and poor OOS is overfit.
* Once you have looked at OOS results and adjusted a rule because of them, that data is no longer held out. Re-test on new recordings.

**Cautions.**
* The baseline (all candidates) is usually negative: round-trip fees plus spread cost money before any edge. A filter has to beat that baseline, not zero alone.
* Many filters are tried, so some will look good by chance. Multiple-testing inflates the sample you need; treat any single result from a small number of windows as a hypothesis, not a finding.
* Rough sample size: required independent trades scale with (per-trade return standard deviation / edge)^2; detecting a small edge takes hundreds of trades, so plan for multiple days of recording and hold out an untouched final day.
* The exit rules are held fixed during the study; changing them changes every result.
* Config overrides saved from the Settings drawer live in SQLite and win over `config/settings.yaml` after a restart. Clear `scanner` overrides there if the app does not pick up new values.

## 5. Suggested workflow

1. Record data (`data/raw`) for as long as practical.
2. Run the study with `--split` on a day boundary so a whole untouched day is held out.
3. Compare the baseline against single filters and combinations; look for agreement in sign between IS and OOS.
4. Test candidate settings with a full engine replay, for example:
   `python -m backend.paper_trading.replay --start ... --end ... --profile config/profiles/pre_filters.yaml --profile config/profiles/current.yaml`
5. Only then change `config/settings.yaml`, and re-validate on new data.
