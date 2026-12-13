"""Centralized configuration.

Defaults live in these pydantic models; `config/settings.yaml` overrides them;
selected environment variables (see .env.example) override the YAML. Runtime
edits made through the API are persisted in SQLite by the storage layer and
re-applied on startup via `Settings.merged(overrides)`.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from pathlib import Path
from typing import Any, Literal, Optional

import yaml
from pydantic import BaseModel, Field, field_validator, model_validator

log = logging.getLogger(__name__)

ROOT_DIR = Path(__file__).resolve().parents[2]
DEFAULT_SETTINGS_PATH = ROOT_DIR / "config" / "settings.yaml"


class AppCfg(BaseModel):
    data_mode: Literal["mock", "live"] = "live"  # mock (synthetic data) only when explicitly requested: --mode mock / DATA_MODE=mock
    host: str = "127.0.0.1"
    port: int = 8000
    log_level: str = "INFO"
    log_json: bool = False
    engine_tick_ms: int = 500
    state_push_interval_ms: int = 500
    data_dir: str = "data"
    sqlite_path: str = "data/btc_edge.sqlite"
    record_raw_events: bool = True
    cors_origins: list[str] = ["http://localhost:5173", "http://127.0.0.1:5173"]


class CoinbaseCfg(BaseModel):
    ws_url: str = "wss://advanced-trade-ws.coinbase.com"
    rest_url: str = "https://api.coinbase.com/api/v3/brokerage"
    product_id: str = "BTC-USD"
    book_snapshot_depth: int = 200  # levels per side kept in BookSnapshot
    backfill_limits: dict[str, int] = {"ONE_MINUTE": 350, "FIVE_MINUTE": 300, "FIFTEEN_MINUTE": 200}
    reconnect_backoff_s: list[float] = [1, 2, 5, 10, 30]
    stale_after_s: float = 5.0
    recent_trades_window_s: int = 900


class KalshiCfg(BaseModel):
    rest_url: str = "https://api.elections.kalshi.com/trade-api/v2"
    ws_url: str = "wss://api.elections.kalshi.com/trade-api/ws/v2"
    ws_sign_path: str = "/trade-api/ws/v2"
    series_ticker: str = "KXBTC15M"
    use_websocket_if_credentials: bool = True
    rest_poll_orderbook_s: float = 1.0
    rest_poll_trades_s: float = 3.0
    discovery_poll_s: float = 10.0
    stale_after_s: float = 5.0
    settlement_window_s: int = 60
    reconnect_backoff_s: list[float] = [1, 2, 5, 10, 30]
    # Fees: Kalshi general quadratic fee = coefficient * C * P * (1 - P), rounded up.
    # Verify against https://kalshi.com/docs/kalshi-fee-schedule.pdf ; series fee_multiplier is applied.
    fee_taker_coefficient: float = 0.07
    fee_maker_coefficient: float = 0.0175
    fee_rounding: Literal["cent", "none"] = "cent"  # round each order's fee up to next cent
    assume_taker: bool = True
    # Official BRTI (CF Benchmarks index Kalshi settles on), see backend/ingestion/brti_feed.py
    brti_index_id: str = "BRTI"
    brti_poll_s: float = 1.0  # REST poll of /live_data/events/{event_ticker} (rolling 60 s BRTI average)
    brti_backoff_max_s: float = 30.0  # exponential backoff cap on 429 / 5xx / network errors
    brti_stale_after_s: float = 6.0  # "brti" feed health is stale when nothing new arrived for this long
    official_spot_max_age_s: float = 3.0  # the official raw BRTI print must be at most this old (local receive time) for any decision
    brti_use_live_data: bool = True
    brti_use_ws: bool = True  # cfbenchmarks_value WS channel (needs API credentials)
    settlement_check: bool = True  # poll the settled market's expiration_value / result via REST
    settlement_check_timeout_s: float = 600.0


class CandleCfg(BaseModel):
    intervals: list[int] = [1, 5, 15, 60, 300, 900]
    max_history: dict[int, int] = {1: 1800, 5: 1440, 15: 960, 60: 720, 300: 600, 900: 400}
    fill_gaps: bool = True  # emit flat zero-volume candles for empty buckets


class IndicatorCfg(BaseModel):
    rsi_period: int = 14
    atr_period: int = 14
    ema_fast: int = 9
    ema_slow: int = 21
    volume_z_window: int = 50
    realized_vol_window: int = 120
    timeframes: list[int] = [15, 60, 300]


class LiquidityCfg(BaseModel):
    enabled: bool = True
    timeframes: list[int] = [15, 60, 300]
    swing_left: int = 3
    swing_right: int = 3
    equal_level_tolerance_atr: float = 0.10
    min_sweep_atr: float = 0.05  # minimum penetration beyond level (ATR units)
    max_sweep_atr: float = 1.50  # deeper than this = likely breakout, not sweep
    reclaim_max_bars: int = 3  # must reclaim within N bars of the sweep timeframe
    breakout_confirm_bars: int = 3  # closes beyond level => failed sweep / breakout
    lookback_bars: int = 200
    sweep_memory_s: int = 600  # how long sweeps remain relevant


class LevelsCfg(BaseModel):
    enabled: bool = True
    timeframes: list[int] = [60, 300, 900]
    cluster_tolerance_atr: float = 0.25
    round_number_steps: list[float] = [100.0, 500.0, 1000.0]
    round_number_range_atr: float = 6.0
    volume_profile_bins: int = 60
    volume_profile_lookback_bars: int = 240
    book_wall_multiple: float = 4.0  # size >= multiple * median level size
    book_wall_max_distance_bps: float = 25.0
    # Coinbase book walls are flow data in COINBASE prices. "off" (default, exact): walls never produce a level price.
    # "mapped": wall prices are moved into BRTI space by the live (official BRTI - Coinbase mid) difference of that second.
    book_wall_mode: Literal["off", "mapped"] = "off"
    recency_halflife_s: float = 3600.0
    max_zones: int = 10
    zone_proximity_atr: float = 0.5  # "at" a zone if within this distance


class FvgCfg(BaseModel):
    enabled: bool = True
    timeframes: list[int] = [15, 60, 300]
    min_size_atr: float = 0.05
    max_age_bars: int = 200
    max_active_per_tf: int = 8


class StructureCfg(BaseModel):
    enabled: bool = True
    context_timeframes: list[int] = [300, 900]
    confirm_timeframes: list[int] = [15, 60]
    swing_left: int = 3
    swing_right: int = 3
    range_threshold_atr: float = 0.5


class OrderFlowCfg(BaseModel):
    enabled: bool = True
    obi_depth_levels: int = 25
    obi_max_distance_bps: float = 10.0
    cvd_window_s: int = 300
    cvd_slope_window_s: int = 60
    rel_volume_window_s: int = 60
    rel_volume_baseline_s: int = 900
    volume_spike_z: float = 2.0
    absorption_min_volume_z: float = 1.5
    absorption_max_move_atr: float = 0.15
    divergence_lookback_s: int = 300
    wall_multiple: float = 4.0


class ReversalCfg(BaseModel):
    weights: dict[str, float] = {
        "sweep": 25,
        "sr": 15,
        "structure": 15,
        "orderflow": 15,
        "volume_absorption": 10,
        "fvg": 10,
        "momentum": 10,
    }
    enabled: dict[str, bool] = {k: True for k in ["sweep", "sr", "structure", "orderflow", "volume_absorption", "fvg", "momentum"]}
    # Correlated factors share a combined cap so they cannot inflate the score.
    correlation_groups: list[dict[str, Any]] = [
        {"factors": ["orderflow", "volume_absorption"], "cap": 20},
        {"factors": ["structure", "momentum"], "cap": 20},
    ]
    penalties: dict[str, float] = {
        "opposing_momentum": 10,
        "unconfirmed_sweep": 8,
        "nearby_opposing_level": 8,
        "low_volume": 6,
        "conflicting_timeframes": 8,
        "stale_data": 100,
    }
    rsi_oversold: float = 30.0
    rsi_overbought: float = 70.0
    low_volume_z: float = -1.0


class PricingCfg(BaseModel):
    vol_halflife_s: float = 300.0  # EWMA half-life for per-second variance (fed the official BRTI prints)
    vol_long_halflife_s: float = 1800.0
    vol_sample_interval_s: int = 1
    vol_floor_annual: float = 0.15
    vol_cap_annual: float = 3.0
    vol_multipliers: list[float] = [0.75, 1.0, 1.35]  # uncertainty band
    # Legacy proxy->BRTI basis knobs of the pricing functions. The engine prices directly off the official BRTI print:
    # it always passes basis 0 / known and `official_extra_sd` (no basis is ever calibrated).
    basis_enabled: bool = True
    basis_max_abs: float = 75.0
    basis_unknown_sd: float = 10.0
    basis_known_sd: float = 3.0
    official_extra_sd: float = 0.0  # USD sd added to the settlement model on top of the volatility (official prints are exact)
    tick_size: float = 0.01
    window_min_coverage: float = 0.8  # in the settlement window at least this share of the elapsed seconds must have an official print
    settle_sample_offset_s: float = 1.0  # the last BRTI value averaged for settlement is stamped close - 1 s (verified vs Kalshi)
    official_settle_wait_s: float = 20.0  # paper trades wait this long for Kalshi's expiration_value before using the raw-print average


class ProjectionCfg(BaseModel):
    horizons_s: list[int] = [15, 30, 60, 120]
    scenario_price_steps: int = 9
    scenario_step_atr: float = 0.5
    exit_slippage_ticks: int = 1
    min_exit_half_spread: float = 0.01
    invalidation_buffer_atr: float = 0.15
    invalidation_horizon_s: int = 30


class ScannerCfg(BaseModel):
    weights: dict[str, float] = {"reversal": 0.40, "valuation": 0.30, "upside": 0.15, "liquidity": 0.10, "time": 0.05}
    valuation_full_scale: float = 0.10  # $ undervaluation mapping to 1.0
    upside_full_scale: float = 0.15
    liquidity_target_contracts: float = 50.0
    time_full_score_s: float = 360.0
    min_reversal_score: float = 70.0
    min_opportunity_score: float = 75.0
    min_undervaluation: float = 0.05
    min_net_upside: float = 0.05
    # Percentage gates (cheap contracts): a gate passes if EITHER the absolute ($) OR the percentage threshold is met
    min_undervaluation_pct: float = 0.25  # undervaluation / entry ask
    min_net_upside_pct: float = 0.40  # net upside / (entry ask + entry fee per contract)
    valuation_full_scale_pct: float = 0.50  # pct undervaluation mapping to 1.0 (max with the $ scale)
    upside_full_scale_pct: float = 0.80  # pct net upside mapping to 1.0 (max with the $ scale)
    max_spread: float = 0.03
    min_risk_reward: float = 2.0
    min_time_remaining_s: float = 180.0
    max_hold_s: float = 120.0
    min_entry_price: float = 0.03
    max_entry_price: float = 0.90
    contracts_per_trade: float = 10.0  # only used when paper.sizing_mode == "contracts"
    depth_ticks: int = 2
    signal_cooldown_s: float = 90.0
    # Classification thresholds for setup_type (display only; gates above decide signals)
    undervaluation_display_min: float = 0.03
    undervaluation_display_min_pct: float = 0.15  # display test passes if >= $ min OR >= this fraction of ask
    reversal_display_min: float = 60.0
    # Added by pricing worker
    min_target_distance_atr: float = 0.25  # BTC target must be >= this many ATR away
    fallback_atr_bps: float = 4.0  # ATR fallback (bps of price) when no 60s ATR available
    preferred_exit_horizon_s: int = 60  # projection point used for projected_exit_bid (if <= max_hold_s)
    # --- ENTRY-TIMING GATES (added after the entry study, docs/ENTRY_STUDY.md; shared feature code: opportunity_scanner/entry_features.py).
    # Every gate is OFF at its code default (0 / false) so profiles and tests that predate it behave exactly as before;
    # config/settings.yaml sets the chosen values. All "ATR" distances use the 60 s ATR of the official BRTI.
    require_flow_alignment: bool = False  # Coinbase order-book imbalance must favour this side: obi * (+1 UP / -1 DOWN) > min_flow_obi
    min_flow_obi: float = 0.0
    contract_momentum_s: float = 0.0  # > 0: this side's best bid must have risen by >= min_contract_momentum ($) over this many seconds (0 = not falling)
    min_contract_momentum: float = 0.0
    btc_momentum_s: float = 0.0  # > 0: the official BRTI must have moved >= min_btc_momentum_atr ATR in the trade direction over this many seconds
    min_btc_momentum_atr: float = 0.0
    require_confirmed_reversal: bool = False  # a CHoCH/BOS in the trade direction (confirm timeframes) OR price >= min_move_off_extreme_atr ATR off the swept extreme
    min_move_off_extreme_atr: float = 0.5
    require_fv_low_above_ask: bool = False  # robust edge: the LOW end of the volatility band of the fair value must be >= ask + min_fv_low_edge
    min_fv_low_edge: float = 0.0
    min_invalidation_distance_atr: float = 0.0  # reject entries whose invalidation (stop) is closer than this many ATR (noise stops)
    max_time_remaining_s: float = 0.0  # > 0: reject entries with MORE than this many seconds left (too early in the window)


class ExitCfg(BaseModel):
    reversal_drop_points: float = 20.0
    orderflow_flip_obi: float = 0.35
    # optional orderflow_flip refinements (defaults = the original behaviour exactly)
    orderflow_flip_enabled: bool = True  # false = never emit the orderflow_flip exit
    orderflow_flip_persist_s: float = 0.0  # > 0: the flip condition must hold continuously this many seconds before the exit fires
    orderflow_flip_min_loss_pct: float = 0.0  # > 0: a trade only exits on orderflow_flip while its net P&L (after round-trip fees) <= -this fraction of entry cost
    edge_lost_margin: float = 0.0  # exit if fair value - bid < margin
    expiry_buffer_s: float = 75.0
    take_profit_enabled: bool = True
    take_profit_pct: float = 0.40  # NET profit after round-trip fees as a fraction of entry cost per contract
    # Hard stop-loss: exit when the bid falls to the price at which the NET loss after round-trip fees reaches
    # stop_loss_pct of entry cost per contract (so a trade never loses the whole stake). Also fires when there has
    # been no bid at all for stop_no_bid_s seconds while a position is open.
    stop_loss_enabled: bool = True
    stop_loss_pct: float = 0.50
    stop_no_bid_s: float = 3.0
    # Hold-to-settlement: when the settlement model is confident the held contract finishes in the money, stop selling
    # (take-profit, thesis exits, max-hold, expiry buffer are suppressed) and let it settle at $1. Hysteresis: enter HOLD
    # at confidence >= hold_enter_prob, leave it below hold_exit_prob. The hard stop-loss always applies while bids exist.
    hold_to_settle_enabled: bool = True
    hold_enter_prob: float = 0.90
    hold_exit_prob: float = 0.75
    hold_use_band_low: bool = True  # confidence = lowest probability across the vol band for this side (else the centre)
    hold_min_bid_check: bool = True  # only enter HOLD while a bid exists above the stop-loss bid (position still exitable)
    # WORKING positions: the soft defensive exits (reversal_decay, orderflow_flip) only measure whether the ENTRY setup is
    # still present, so they are suppressed while a trade is "working" = btc_target reached since entry (latched) OR the
    # current best bid already nets >= 0 after round-trip fees on the trade's remaining qty. false = old behaviour.
    soft_exits_only_when_not_working: bool = True
    # once btc_target was reached (latched) each policy trade gets a breakeven stop (bid <= the lowest tick bid that nets >= 0
    # after fees on the remaining qty -> exit "breakeven_stop"). The tighter of it and the hard stop applies.
    breakeven_stop_after_target: bool = True
    # a working trade's max hold is extended once by this many seconds (needs soft_exits_only_when_not_working)
    max_hold_extend_when_working_s: float = 180.0
    # TRAILING TAKE-PROFIT: arms once net P&L after fees >= trail_arm_pct; fixed TP levels never sell by themselves. Sells when the
    # bid gives back trail_giveback_pct_of_gain of (peak - entry) (at least trail_min_ticks ticks / the spread), confirmed for
    # trail_confirm_s seconds; never below the floor (breakeven, then the policy TP bid once reached). false = fixed take-profits.
    trailing_enabled: bool = True
    trail_arm_pct: float = 0.10  # the trail arms once net P&L after round-trip fees on the remaining qty is >= +10% of entry cost
    # headroom scaling: effective arm = max(trail_arm_min_pct, min(trail_arm_pct, trail_arm_headroom_frac x best achievable net gain
    # at a 0.99 sale)). The same cap limits each policy's TP-floor lift, so an unreachable level never blocks the trail.
    trail_arm_headroom_frac: float = 0.35
    trail_arm_min_pct: float = 0.06
    trail_giveback_pct_of_gain: float = 0.25
    runner_giveback_pct_of_gain: float = 0.40  # the runner of a trim policy trails wider
    trail_min_ticks: int = 3
    trail_confirm_s: float = 2.0

    @field_validator("stop_loss_pct")
    @classmethod
    def _stop_pct_range(cls, v: float) -> float:
        if not (0.0 < v < 1.0):
            raise ValueError("exits.stop_loss_pct must satisfy 0 < pct < 1 (fraction of entry cost lost at the stop)")
        return v

    @model_validator(mode="after")
    def _hold_range(self) -> "ExitCfg":
        if not (0.0 < self.hold_exit_prob <= self.hold_enter_prob <= 1.0):
            raise ValueError("exits: need 0 < hold_exit_prob <= hold_enter_prob <= 1")
        return self


def _default_exit_policies() -> list[dict]:
    return [
        {"name": "full40", "tp_pct": 0.40, "trim_fraction": 0.0, "runner_tp_pct": None, "runner_breakeven_stop": False},
        {"name": "full60", "tp_pct": 0.60, "trim_fraction": 0.0, "runner_tp_pct": None, "runner_breakeven_stop": False},
        {"name": "full80", "tp_pct": 0.80, "trim_fraction": 0.0, "runner_tp_pct": None, "runner_breakeven_stop": False},
        {"name": "trim40_run80", "tp_pct": 0.40, "trim_fraction": 0.5, "runner_tp_pct": 0.80, "runner_breakeven_stop": True},
    ]


class PaperCfg(BaseModel):
    enabled: bool = True
    execution_delay_ms: int = 500
    exit_delay_ms: Optional[int] = None  # None = exits use execution_delay_ms too; set to model a different (e.g. human) exit latency
    # Position sizing (shared by the scanner's execution estimates, the paper trader and replay):
    #   "dollars"   -> N = largest integer >= 1 whose total entry cost (ask-walk fills within max_entry_slippage + the
    #                  Kalshi entry fee of an N-contract order, cent-rounded) is <= dollars_per_trade
    #   "contracts" -> fixed size: `quantity` (paper) / scanner.contracts_per_trade (scanner estimates); legacy behaviour
    sizing_mode: str = "contracts"
    dollars_per_trade: float = 5.0
    quantity: float = 10.0  # contracts mode only
    max_entry_slippage: float = 0.01  # abort fill if ask rose more than this
    # Exit rules compared side by side: every signal opens one paper trade per policy (same entry fill).
    # {name, tp_pct (net-of-fees profit / entry cost), trim_fraction (0 = sell all at tp_pct), runner_tp_pct, runner_breakeven_stop}
    # Empty list = legacy single trade that exits on any scanner exit alert.
    exit_policies: list[dict] = Field(default_factory=_default_exit_policies)
    primary_policy: str = "full40"  # policy shown in the Simple view / back-compat /api/paper/metrics
    allow_partial: bool = True
    # Added by pricing worker
    entry_book_wait_s: float = 10.0  # give up (not_filled) if no valid book this long after fill due
    settle_wait_s: float = 60.0  # after close, wait this long for a settle estimate before using last bid

    @field_validator("sizing_mode")
    @classmethod
    def _sizing_mode(cls, v: str) -> str:
        if v not in ("dollars", "contracts"):
            raise ValueError('paper.sizing_mode must be "dollars" or "contracts"')
        return v

    @field_validator("dollars_per_trade")
    @classmethod
    def _dollars_pos(cls, v: float) -> float:
        if v <= 0:
            raise ValueError("paper.dollars_per_trade must be > 0")
        return v


class AlertCfg(BaseModel):
    desktop: bool = True
    audio: bool = True


class Settings(BaseModel):
    app: AppCfg = Field(default_factory=AppCfg)
    coinbase: CoinbaseCfg = Field(default_factory=CoinbaseCfg)
    kalshi: KalshiCfg = Field(default_factory=KalshiCfg)
    candles: CandleCfg = Field(default_factory=CandleCfg)
    indicators: IndicatorCfg = Field(default_factory=IndicatorCfg)
    liquidity: LiquidityCfg = Field(default_factory=LiquidityCfg)
    levels: LevelsCfg = Field(default_factory=LevelsCfg)
    fvg: FvgCfg = Field(default_factory=FvgCfg)
    structure: StructureCfg = Field(default_factory=StructureCfg)
    orderflow: OrderFlowCfg = Field(default_factory=OrderFlowCfg)
    reversal: ReversalCfg = Field(default_factory=ReversalCfg)
    pricing: PricingCfg = Field(default_factory=PricingCfg)
    projection: ProjectionCfg = Field(default_factory=ProjectionCfg)
    scanner: ScannerCfg = Field(default_factory=ScannerCfg)
    exits: ExitCfg = Field(default_factory=ExitCfg)
    paper: PaperCfg = Field(default_factory=PaperCfg)
    alerts: AlertCfg = Field(default_factory=AlertCfg)

    def merged(self, overrides: dict[str, Any]) -> "Settings":
        """Return a new Settings with a nested partial dict deep-merged in."""
        return Settings.model_validate(_deep_merge(self.model_dump(), overrides))

    def config_warnings(self) -> list[str]:
        """Inconsistent-but-valid settings worth a warning. The effective exit is capped at the take-profit price,
        so a net-upside % gate above the take-profit % can never be met through the % route."""
        out: list[str] = []
        sc, ex, pp = self.scanner, self.exits, self.paper
        if ex.take_profit_enabled and sc.min_net_upside_pct > ex.take_profit_pct + 1e-9:
            out.append(f"scanner.min_net_upside_pct {sc.min_net_upside_pct:.2f} > exits.take_profit_pct {ex.take_profit_pct:.2f}: "
                       "the % net-upside gate can never pass (effective exit is capped at take-profit)")
        if not ex.stop_loss_enabled:
            out.append("exits.stop_loss_enabled is false: trades have NO hard stop-loss and can lose the whole stake")
        prim = next((d for d in pp.exit_policies if d.get("name") == pp.primary_policy), None)
        if pp.exit_policies and prim is None:
            out.append(f"paper.primary_policy {pp.primary_policy!r} is not in paper.exit_policies")
        elif prim is not None and sc.min_net_upside_pct > float(prim.get("tp_pct", 0.0)) + 1e-9:
            out.append(f"scanner.min_net_upside_pct {sc.min_net_upside_pct:.2f} > primary policy {pp.primary_policy!r} tp_pct "
                       f"{float(prim.get('tp_pct', 0.0)):.2f}")
        return out

    def config_hash(self) -> str:
        """Stable short hash identifying analysis-relevant settings (for signal provenance)."""
        d = self.model_dump()
        d.pop("app", None)
        blob = json.dumps(d, sort_keys=True, default=str).encode()
        return hashlib.sha256(blob).hexdigest()[:12]


class Secrets(BaseModel):
    """Credentials come ONLY from the environment. Never serialized to the frontend."""

    kalshi_api_key_id: Optional[str] = None
    kalshi_private_key_path: Optional[str] = None  # path to a PEM file
    kalshi_private_key: Optional[str] = None  # the key inline (PEM text, "\\n" escapes ok, or bare base64 PKCS#8)
    coinbase_api_key: Optional[str] = None  # optional; public market data needs none

    @property
    def has_kalshi(self) -> bool:
        from backend.ingestion.kalshi_auth import key_is_loadable

        return bool(self.kalshi_api_key_id and key_is_loadable(self.key_spec))

    @property
    def key_spec(self) -> Optional[str]:
        """What to hand to kalshi_auth.load_key_material: inline key if given, else the key file path."""
        return self.kalshi_private_key or self.kalshi_private_key_path


def _deep_merge(base: dict[str, Any], over: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def _load_dotenv() -> None:
    try:
        from dotenv import load_dotenv

        # precedence: real environment > .env.local > .env
        load_dotenv(ROOT_DIR / ".env.local", override=False)
        load_dotenv(ROOT_DIR / ".env", override=False)
    except ImportError:  # pragma: no cover
        pass


def load_settings(path: Optional[Path | str] = None) -> Settings:
    _load_dotenv()
    p = Path(path) if path else Path(os.environ.get("BTC_EDGE_CONFIG", DEFAULT_SETTINGS_PATH))
    raw: dict[str, Any] = {}
    if p.exists():
        raw = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    settings = Settings.model_validate(raw)
    for w in settings.config_warnings():
        log.warning("config: %s", w)
    env_over: dict[str, Any] = {}
    if os.environ.get("DATA_MODE"):
        env_over.setdefault("app", {})["data_mode"] = os.environ["DATA_MODE"].strip().lower()
    if os.environ.get("BTC_EDGE_PORT"):
        env_over.setdefault("app", {})["port"] = int(os.environ["BTC_EDGE_PORT"])
    if os.environ.get("LOG_LEVEL"):
        env_over.setdefault("app", {})["log_level"] = os.environ["LOG_LEVEL"]
    if os.environ.get("KALSHI_REST_URL"):
        env_over.setdefault("kalshi", {})["rest_url"] = os.environ["KALSHI_REST_URL"]
    if os.environ.get("KALSHI_WS_URL"):
        env_over.setdefault("kalshi", {})["ws_url"] = os.environ["KALSHI_WS_URL"]
    return settings.merged(env_over) if env_over else settings


def load_secrets() -> Secrets:
    """Credentials from the environment (.env.local / .env). Secret values are never logged."""
    _load_dotenv()
    from backend.ingestion.kalshi_auth import key_is_loadable

    inline = os.environ.get("KALSHI_PRIVATE_KEY") or None
    path = os.environ.get("KALSHI_PRIVATE_KEY_PATH") or None
    if path:
        try:
            exists = os.path.isfile(path)
        except (OSError, ValueError):
            exists = False
        if not exists:
            if inline is None and key_is_loadable(path):
                log.warning("KALSHI_PRIVATE_KEY_PATH holds the key itself, not a file path; accepting it - rename the variable to KALSHI_PRIVATE_KEY")
                inline = path
            else:
                log.warning("KALSHI_PRIVATE_KEY_PATH does not point to an existing file")
            path = None
    return Secrets(
        kalshi_api_key_id=os.environ.get("KALSHI_API_KEY_ID") or None,
        kalshi_private_key_path=path,
        kalshi_private_key=inline,
        coinbase_api_key=os.environ.get("COINBASE_API_KEY") or None,
    )
