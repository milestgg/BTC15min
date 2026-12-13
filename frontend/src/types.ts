// Mirrors backend/core/models.py (to_jsonable output). Timestamps: epoch seconds.
// Kalshi prices are dollars (0-1). UP = YES, DOWN = NO.

export type Direction = 'UP' | 'DOWN';
export type Bias = 'bullish' | 'bearish';
export type SetupType = 'settlement_undervaluation' | 'reversal_opportunity' | 'combined' | 'none';

export interface Candle {
  start: number;
  interval: number;
  open: number;
  high: number;
  low: number;
  close: number;
  volume: number;
  buy_volume: number;
  sell_volume: number;
  trades: number;
  closed: boolean;
}

export interface KalshiMarket {
  ticker: string;
  event_ticker: string;
  series_ticker: string;
  title: string;
  open_ts: number;
  close_ts: number;
  expected_expiration_ts: number | null;
  strike: number | null;
  strike_type: string;
  status: string;
  rules_primary: string;
  rules_secondary: string;
  price_ranges: Record<string, string>[];
  fee_type: string;
  fee_multiplier: number;
  settlement_window_s: number;
  is_mock: boolean;
  tau_s?: number;
}

export interface FeedHealth {
  name: string;
  connected: boolean;
  last_msg_ts: number | null;
  latency_ms: number | null;
  stale: boolean;
  reconnects: number;
  gaps: number;
  detail: string;
}

export interface IndicatorState {
  timeframe: number;
  rsi: number | null;
  vwap: number | null;
  atr: number | null;
  ema9: number | null;
  ema21: number | null;
  realized_vol_annual: number | null;
  volume_z: number | null;
}

export interface Zone {
  kind: 'support' | 'resistance';
  low: number;
  high: number;
  strength: number;
  touches: number;
  sources: string[];
  timeframe: number;
  last_touch_ts: number | null;
  mid?: number;
}

export interface LiquidityLevel {
  price: number;
  side: 'buy_side' | 'sell_side';
  kind: string;
  strength: number;
  timeframe: number;
  ts: number;
  swept: boolean;
}

export interface Sweep {
  ts: number;
  direction: Bias;
  level_price: number;
  level_kind: string;
  extreme_price: number;
  timeframe: number;
  status: 'pending' | 'confirmed' | 'failed';
  quality: number;
  components: Record<string, number>;
  reclaim_s: number | null;
}

export interface FVG {
  id: string;
  direction: Bias;
  timeframe: number;
  top: number;
  bottom: number;
  created_ts: number;
  size: number;
  age_bars: number;
  fill_pct: number;
  active: boolean;
  invalidated: boolean;
  distance: number;
}

export interface SwingPoint {
  ts: number;
  price: number;
  kind: 'high' | 'low';
  label: string;
  timeframe: number;
  confirmed_ts: number;
}

export interface StructureEvent {
  ts: number;
  kind: 'BOS' | 'CHoCH';
  direction: Bias;
  price: number;
  timeframe: number;
}

export interface StructureState {
  timeframe: number;
  trend: 'bullish' | 'bearish' | 'range';
  swings: SwingPoint[];
  events: StructureEvent[];
  failed_breakouts: Record<string, unknown>[];
}

export type PriceLevel = [number, number];

export interface OrderFlowState {
  obi: number | null;
  cvd: number;
  cvd_slope: number;
  aggressive_buy_vol: number;
  aggressive_sell_vol: number;
  rel_volume: number | null;
  volume_z: number | null;
  volume_spike: boolean;
  buy_pressure: number;
  bid_walls: PriceLevel[];
  ask_walls: PriceLevel[];
  replenishment: Record<string, number>;
  absorption: Bias | null;
  divergence: Bias | null;
  notes: string[];
}

export interface FactorContribution {
  factor: string;
  points: number;
  max_points: number;
  enabled: boolean;
  reasons: string[];
}

export interface Penalty {
  name: string;
  points: number;
  reason: string;
}

export interface ReversalScore {
  direction: Bias;
  score: number;
  raw_score: number;
  classification: string;
  factors: FactorContribution[];
  penalties: Penalty[];
  thesis: string;
}

export interface Target {
  price: number;
  source: string;
  label: string;
}

export interface FairValue {
  ts: number;
  ref_price: number;
  strike: number;
  tau_s: number;
  sigma_per_sec: number;
  p_up: number;
  p_up_low: number;
  p_up_high: number;
  up_value: number;
  down_value: number;
  delta_up_per_100: number;
  theta_up_per_min: number;
  mean_settlement: number;
  sd_settlement: number;
  in_averaging_window: boolean;
  observed_samples: number;
  basis: number;
  basis_known: boolean;
}

export interface ContractQuote {
  direction: Direction;
  ts: number;
  bid: number | null;
  ask: number | null;
  bid_size: number;
  ask_size: number;
  spread: number | null;
  ask_depth: number;
  bid_depth: number;
}

export interface ProjectionPoint {
  horizon_s: number;
  btc_price: number;
  tau_s: number;
  fair_value_up: number;
  fair_value_down: number;
  exit_bid_up: number;
  exit_bid_down: number;
}

export interface Projection {
  direction: Direction;
  btc_target: number | null;
  target_source: string;
  btc_invalidation: number | null;
  points: ProjectionPoint[];
  invalidation_value: number | null;
  invalidation_bid: number | null;
}

export interface ContractEvaluation {
  direction: Direction;
  quote: ContractQuote;
  fair_value: number | null;
  fair_value_low: number | null;
  fair_value_high: number | null;
  undervaluation: number | null;
  reversal_score: number;
  opportunity_score: number;
  components: Record<string, number>;
  setup_type: SetupType;
  btc_target: number | null;
  target_source: string;
  btc_invalidation: number | null;
  projected_exit_bid: number | null;
  /** lowest tick price giving the take-profit % net after fees */
  take_profit_bid?: number | null;
  /** highest tick price at which the net loss after fees reaches the stop-loss % (hard stop) */
  stop_loss_bid?: number | null;
  /** min(projected_exit_bid, take_profit_bid): the realistic exit used for upside / risk-reward */
  effective_exit_bid?: number | null;
  undervaluation_pct?: number | null;
  net_upside_pct?: number | null;
  invalidation_bid: number | null;
  est_fees: number;
  net_upside: number | null;
  downside: number | null;
  risk_reward: number | null;
  /** contracts the sizing rule picks for this side ($ budget mode: largest N whose entry cost incl. fee fits) */
  quantity?: number;
  budget?: number | null;
  /** estimated entry cost incl. fee for `quantity` */
  stake?: number | null;
  qualifies: boolean;
  failed_gates: string[];
  explanation: string[];
}

export interface Signal {
  id: string;
  ts: number;
  ticker: string;
  direction: Direction;
  setup_type: SetupType;
  btc_price: number;
  strike: number;
  tau_s: number;
  entry_ask: number;
  fair_value: number;
  undervaluation: number;
  bull_score: number;
  bear_score: number;
  reversal_score: number;
  opportunity_score: number;
  btc_target: number | null;
  btc_invalidation: number | null;
  projected_exit_bid: number | null;
  invalidation_bid: number | null;
  net_profit_est: number | null;
  downside_est: number | null;
  risk_reward: number | null;
  /** sizing at signal time */
  quantity?: number;
  budget?: number | null;
  stake?: number | null;
  max_hold_s: number;
  explanation: string[];
  status: 'active' | 'exited' | 'expired';
  exit_reason: string | null;
  exit_ts: number | null;
  config_hash: string;
  /** BRTI-terms copies of btc_price / btc_target / btc_invalidation (= proxy + basis at signal time) */
  basis?: number;
  btc_price_brti?: number | null;
  btc_target_brti?: number | null;
  btc_invalidation_brti?: number | null;
  take_profit_bid?: number | null;
  take_profit_pct?: number | null;
  /** hard stop: sell when the bid falls to this price (max net loss ≈ stop_loss_pct of entry cost) */
  stop_loss_bid?: number | null;
  stop_loss_pct?: number | null;
  effective_exit_bid?: number | null;
  undervaluation_pct?: number | null;
  net_upside_pct?: number | null;
  /** hold-to-settlement: the model is confident this contract finishes in the money, so exits are suppressed (stop stays) */
  hold_active?: boolean;
  hold_since?: number | null;
  hold_confidence?: number | null;
  btc_target_hit_ts?: number | null;
  working?: boolean;
  max_hold_extended?: boolean;
}

export interface ExitAlert {
  signal_id: string;
  ts: number;
  reason: string;
  detail: string;
  bid: number | null;
}

export interface PaperTrade {
  id: string;
  signal_id: string;
  ticker: string;
  direction: Direction;
  setup_type: SetupType;
  opportunity_score: number;
  qty: number;
  status: 'pending' | 'open' | 'closed' | 'not_filled';
  entry_ts: number | null;
  entry_price: number | null;
  entry_fee: number;
  exit_ts: number | null;
  exit_price: number | null;
  exit_fee: number;
  pnl: number | null;
  exit_reason: string | null;
  mfe: number;
  mae: number;
  hold_s: number | null;
  note: string;
  /** exit-rule name (paper.exit_policies); "default" = legacy single-rule trade */
  policy?: string;
  peak_gain_pct?: number | null;
  stop_loss_bid?: number | null;
  exits?: { ts: number; qty: number; avg_price: number; fee: number; reason: string }[];
  /** true while in (or settled in) HOLD-to-settlement mode */
  held_to_settle?: boolean;
  hold_entered_ts?: number | null;
  hold_confidence_at_entry?: number | null;
  hold_confidence?: number | null;
  hold_exited_ts?: number | null;
  /** set once BTC reached its target since entry (stays set); working = latched or in net profit at the best bid */
  working_latched_ts?: number | null;
  working?: boolean;
  breakeven_stop_bid?: number | null;
  /** trailing take-profit: armed at +10% net; sells when bid <= trail_bid (never below trail_floor_bid) */
  trailing?: boolean;
  trailing_armed_ts?: number | null;
  peak_bid?: number | null;
  trail_bid?: number | null;
  trail_floor_bid?: number | null;
}

export interface PolicyCompareRow {
  policy: string;
  trades: number;
  wins: number;
  losses: number;
  win_rate: number | null;
  net_pnl: number;
  avg_pnl: number | null;
  avg_stake?: number | null;
  return_on_stake?: number | null;
  profit_factor: number | null;
  max_drawdown: number;
  avg_hold_s: number | null;
  /** worst single-trade net loss as a fraction of its entry cost (0 = no losing trade) */
  max_loss_pct?: number | null;
  /** trades closed by the hard stop-loss */
  stopped_out?: number | null;
  /** trades held to settlement (exit_reason held_to_settlement) */
  held_count?: number | null;
  held_wins?: number | null;
  held_losses?: number | null;
  held_net_pnl?: number | null;
  avg_peak_gain_pct: number | null;
  peak_ge_40: number | null;
  peak_ge_60: number | null;
  peak_ge_80: number | null;
  peak_ge_100: number | null;
}

export interface Analysis {
  zones: Zone[];
  liquidity_levels: LiquidityLevel[];
  sweeps: Sweep[];
  fvgs: FVG[];
  structure: Record<string, StructureState>;
  orderflow: OrderFlowState;
  bullish: ReversalScore | null;
  bearish: ReversalScore | null;
  nearest_support: Zone | null;
  nearest_resistance: Zone | null;
  nearest_support_to_strike: Zone | null;
  nearest_resistance_to_strike: Zone | null;
  targets_up: Target[];
  targets_down: Target[];
}

export interface ScenarioGrid {
  prices: number[];
  horizons: number[];
  up: number[][];
  down: number[][];
}

export interface StateSnapshot {
  ts: number;
  mode: 'mock' | 'live';
  btc: {
    /** the live official raw BRTI print; null when it is missing/stale (signals are then disabled) */
    price: number | null;
    price_source?: 'brti_official' | 'unavailable';
    official_available?: boolean;
    official_unavailable_reason?: string | null;
    brti_spot_ts?: number | null;
    brti_spot_age_s?: number | null;
    brti_spot?: number | null;
    brti_spot_official?: boolean;
    /** Kalshi's rolling 60 s BRTI average (live_data): settlement cross-check only, never a decision input */
    brti_avg60?: number | null;
    brti_avg60_ts?: number | null;
    brti_avg60_age_s?: number | null;
    brti_source?: 'kalshi_ws_raw' | 'kalshi_live_data_avg60' | 'none';
    coinbase_price?: number | null;
    basis_source?: 'official_spot' | 'official_avg60' | 'open_strike' | 'none';
    basis_age_s?: number | null;
    basis_sd?: number;
    brti_mock?: boolean;
    bid: number | null;
    ask: number | null;
    mid: number | null;
    ref_price: number | null;
    basis: number;
    basis_known: boolean;
    /** legacy: equals market.strike (there is no proxy price space any more) */
    strike_proxy?: number | null;
    ts: number | null;
  };
  market: (KalshiMarket & {
    tau_s: number;
    settlement_avg_so_far?: number | null;
    settlement_avg_so_far_n?: number;
    settlement_projected?: number | null;
    settlement_official?: number | null;
    settlement_official_source?: string | null;
    settlement_result?: string | null;
  }) | null;
  warnings?: string[];
  last_settlement?: {
    ticker: string; close_ts: number; strike: number | null; value: number | null; source: string | null; official: boolean;
    result_calc: string | null; result_kalshi: string | null;
  } | null;
  health: FeedHealth[];
  signals_enabled: boolean;
  disabled_reasons: string[];
  regime: string;
  volatility: { sigma_per_sec: number | null; annualized: number | null; atr_60: number | null };
  indicators: Record<string, IndicatorState>;
  analysis: Analysis | null;
  fair_value: FairValue | null;
  contracts: { UP: ContractEvaluation | null; DOWN: ContractEvaluation | null };
  projections: { UP: Projection | null; DOWN: Projection | null };
  scenario_grid: ScenarioGrid | null;
  no_trade: { active: boolean; reasons: string[] };
  active_signals: Signal[];
  recent_exit_alerts: ExitAlert[];
  /** hold_start / hold_end events (informational; not exits) */
  recent_hold_events?: ExitAlert[];
  /** current hold-to-settlement status per active signal / open paper trade */
  hold?: { enabled: boolean; signals: Record<string, { holding: boolean; since: number | null; confidence: number | null }>; trades: Record<string, { holding: boolean; since: number | null; confidence: number | null; policy: string }> };
  paper: { open_trades: PaperTrade[]; metrics: Record<string, unknown> };
}

export interface OverlayPoint {
  time: number;
  value: number;
}

export type PriceSource = 'brti' | 'coinbase';

export interface CandlesResponse {
  tf: number;
  source?: PriceSource;
  meta?: { source?: string; label?: string; price_source?: 'official_raw' | 'unavailable'; backfilled_from?: number; backfilled_to?: number };
  /** official rolling 60 s BRTI average, 1 s points (BRTI mode only) */
  brti_avg60?: { time: number; value: number }[];
  candles: Candle[];
  overlays: { vwap?: OverlayPoint[]; ema9?: OverlayPoint[]; ema21?: OverlayPoint[] };
}

export interface ScenarioResult {
  btc_price: number;
  horizon_s: number;
  tau_after_s: number;
  up_value: number;
  down_value: number;
  up_low: number;
  up_high: number;
  mean: number;
  sd: number;
}

export type WsMessage =
  | { type: 'state'; data: StateSnapshot }
  | { type: 'candle'; tf: number; source?: PriceSource; data: Candle }
  | { type: 'signal'; data: Signal }
  | { type: 'exit_alert'; data: ExitAlert }
  | { type: 'paper_trade'; data: PaperTrade };

export type ConnStatus = 'connecting' | 'open' | 'closed' | 'fixture';

export type DeepPartial = { [k: string]: unknown };
