// FIXTURE DATA — only used when the URL contains ?fixture=1. Not real market data.
import { ApiError } from '../errors';
import type {
  PolicyCompareRow,
  Analysis,
  Candle,
  CandlesResponse,
  ContractEvaluation,
  ExitAlert,
  FactorContribution,
  PaperTrade,
  Projection,
  ReversalScore,
  ScenarioResult,
  Signal,
  StateSnapshot,
} from '../types';

/** ?fixture=1|signal (active signal, 38 s old = stale) · notrade|wait (no signal) · exit|sellnow (signal just closed, sell alert)
 *  · hold (signal holding to settlement) · buy (fresh 8 s-old signal) · holding (open position with profit-riding active) */
function fixtureVariant(): string {
  try {
    const v = new URLSearchParams(window.location.search).get('fixture');
    if (v === 'wait') return 'notrade';
    if (v === 'sellnow') return 'exit';
    return v === 'notrade' || v === 'exit' || v === 'hold' || v === 'buy' || v === 'holding' ? v : 'signal';
  } catch {
    return 'signal';
  }
}

const PRICE = 94_262.4;
const STRIKE = 94_230.55;

function rng(seed: number) {
  let s = seed >>> 0;
  return () => {
    s = (s + 0x6d2b79f5) >>> 0;
    let t = s;
    t = Math.imul(t ^ (t >>> 15), t | 1);
    t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}

const nowS = () => Math.floor(Date.now() / 1000);

export function fixtureCandles(tf: number, limit = 500): CandlesResponse {
  const r = rng(tf * 7919);
  const now = nowS();
  const lastStart = Math.floor(now / tf) * tf;
  const n = Math.min(limit, 500);
  const sigma = 0.000022 * Math.sqrt(tf) * PRICE; // $ per bar
  const raw: Candle[] = [];
  let x = 0; // mean-reverting offset from PRICE
  for (let i = 0; i < n; i++) {
    const start = lastStart - (n - 1 - i) * tf;
    const o = PRICE + x;
    x = x * 0.985 + (r() - 0.5) * 2 * sigma + Math.sin(i / 17) * sigma * 0.1;
    const c = PRICE + x;
    const h = Math.max(o, c) + r() * sigma * 0.5;
    const l = Math.min(o, c) - r() * sigma * 0.5;
    const vol = (0.4 + r() * 2) * Math.sqrt(tf);
    const bv = vol * (0.35 + r() * 0.3);
    raw.push({ start, interval: tf, open: o, high: h, low: l, close: c, volume: vol, buy_volume: bv, sell_volume: vol - bv, trades: Math.round(vol * 20), closed: i < n - 1 });
  }
  const shift = PRICE - raw[raw.length - 1].close;
  for (const c of raw) {
    c.open += shift;
    c.high += shift;
    c.low += shift;
    c.close += shift;
  }
  const vwap: { time: number; value: number }[] = [];
  const ema9: { time: number; value: number }[] = [];
  const ema21: { time: number; value: number }[] = [];
  let pv = 0;
  let vv = 0;
  let e9 = raw[0].close;
  let e21 = raw[0].close;
  for (const c of raw) {
    const tp = (c.high + c.low + c.close) / 3;
    pv += tp * c.volume;
    vv += c.volume;
    e9 += (c.close - e9) * (2 / 10);
    e21 += (c.close - e21) * (2 / 22);
    vwap.push({ time: c.start, value: pv / vv });
    ema9.push({ time: c.start, value: e9 });
    ema21.push({ time: c.start, value: e21 });
  }
  return { tf, candles: raw, overlays: { vwap, ema9, ema21 } };
}

function factor(factor: string, points: number, max: number, reasons: string[], enabled = true): FactorContribution {
  return { factor, points, max_points: max, enabled, reasons };
}

function buildState(forced?: string): StateSnapshot {
  const now = nowS();
  const closeTs = now + 8 * 60 + 14;
  const openTs = closeTs - 900;
  const c60 = fixtureCandles(60, 60).candles;
  const sweepTs = c60[c60.length - 6].start;
  const fvgTs = c60[c60.length - 14].start;

  const bullish: ReversalScore = {
    direction: 'bullish',
    score: 78,
    raw_score: 86,
    classification: 'Strong',
    thesis: 'Sell-side liquidity at 94,180 swept and reclaimed within 18s with aggressive buying absorbing offers; price holding a 5m support zone.',
    factors: [
      factor('sweep', 21, 25, ['Confirmed sell-side sweep of prev 5m low (94,180.0)', 'Reclaimed in 18s, wick ratio 0.71']),
      factor('sr', 12, 15, ['Inside 5m support zone 94,150–94,190 (strength 74)']),
      factor('structure', 9, 15, ['5m CHoCH bullish at 94,205', '1m HL formed']),
      factor('orderflow', 9, 15, ['OBI +0.31', 'CVD slope +2.4 BTC/min']),
      factor('volume_absorption', 7, 10, ['Bullish absorption: sell volume z=2.1, move < 0.15 ATR']),
      factor('fvg', 8, 10, ['Bullish 1m FVG 94,196–94,208 unfilled (22%)']),
      factor('momentum', 0, 10, ['Momentum factor disabled'], false),
    ],
    penalties: [{ name: 'low_volume', points: 6, reason: 'Relative volume below baseline on 5m' }, { name: 'conflicting_timeframes', points: 2, reason: '15m structure still bearish' }],
  };
  const bearish: ReversalScore = {
    direction: 'bearish',
    score: 22,
    raw_score: 31,
    classification: 'Weak',
    thesis: 'No buy-side sweep; resistance 94,310 distant.',
    factors: [
      factor('sweep', 0, 25, ['No buy-side sweep']),
      factor('sr', 5, 15, ['Resistance zone 94,300–94,320 is 0.04% away']),
      factor('structure', 3, 15, ['15m trend bearish']),
      factor('orderflow', 4, 15, ['OBI +0.31 opposes']),
      factor('volume_absorption', 0, 10, []),
      factor('fvg', 6, 10, ['Bearish 5m FVG 94,290–94,318']),
      factor('momentum', 0, 10, [], false),
    ],
    penalties: [{ name: 'opposing_momentum', points: 9, reason: 'Short-term momentum is up' }],
  };

  const sup = { kind: 'support' as const, low: 94_150, high: 94_190, strength: 74, touches: 3, sources: ['swing', 'vwap'], timeframe: 300, last_touch_ts: now - 70, mid: 94_170 };
  const sup2 = { kind: 'support' as const, low: 94_000, high: 94_035, strength: 52, touches: 2, sources: ['round'], timeframe: 900, last_touch_ts: now - 1900, mid: 94_017.5 };
  const res = { kind: 'resistance' as const, low: 94_300, high: 94_322, strength: 66, touches: 2, sources: ['swing', 'book_wall'], timeframe: 300, last_touch_ts: now - 600, mid: 94_311 };
  const res2 = { kind: 'resistance' as const, low: 94_495, high: 94_510, strength: 40, touches: 1, sources: ['round'], timeframe: 900, last_touch_ts: null, mid: 94_502.5 };

  const analysis: Analysis = {
    zones: [sup, sup2, res, res2],
    liquidity_levels: [
      { price: 94_180, side: 'sell_side', kind: 'prev_5m_low', strength: 70, timeframe: 300, ts: now - 1500, swept: true },
      { price: 94_338, side: 'buy_side', kind: 'equal_highs', strength: 82, timeframe: 60, ts: now - 900, swept: false },
      { price: 94_405, side: 'buy_side', kind: 'prev_15m_high', strength: 64, timeframe: 900, ts: now - 2400, swept: false },
      { price: 94_080, side: 'sell_side', kind: 'swing_low', strength: 48, timeframe: 60, ts: now - 1100, swept: false },
    ],
    sweeps: [
      { ts: sweepTs, direction: 'bullish', level_price: 94_180, level_kind: 'prev_5m_low', extreme_price: 94_168.4, timeframe: 60, status: 'confirmed', quality: 81, components: { magnitude: 0.6, reclaim_speed: 0.85, wick_ratio: 0.71, rel_volume: 0.7, orderflow: 0.66, level_strength: 0.7 }, reclaim_s: 18 },
      { ts: c60[c60.length - 2].start, direction: 'bearish', level_price: 94_276, level_kind: 'swing_high', extreme_price: 94_281.2, timeframe: 15, status: 'pending', quality: 42, components: { magnitude: 0.3, reclaim_speed: 0.4 }, reclaim_s: null },
    ],
    fvgs: [
      { id: 'fvg-1', direction: 'bullish', timeframe: 60, top: 94_208, bottom: 94_196, created_ts: fvgTs, size: 12, age_bars: 13, fill_pct: 22, active: true, invalidated: false, distance: -60 },
      { id: 'fvg-2', direction: 'bearish', timeframe: 300, top: 94_318, bottom: 94_290, created_ts: now - 1800, size: 28, age_bars: 6, fill_pct: 0, active: true, invalidated: false, distance: 41 },
    ],
    structure: {
      '60': {
        timeframe: 60, trend: 'bullish',
        swings: c60.slice(-40).filter((_, i) => i % 6 === 0).map((c, i) => ({ ts: c.start, price: i % 2 ? c.high : c.low, kind: i % 2 ? 'high' as const : 'low' as const, label: ['HL', 'HH', 'HL', 'HH', 'LL', 'HL', 'HH'][i % 7], timeframe: 60, confirmed_ts: c.start + 240 })),
        events: [{ ts: c60[c60.length - 9].start, kind: 'CHoCH', direction: 'bullish', price: 94_205, timeframe: 60 }, { ts: c60[c60.length - 4].start, kind: 'BOS', direction: 'bullish', price: 94_240, timeframe: 60 }],
        failed_breakouts: [],
      },
      '300': { timeframe: 300, trend: 'range', swings: [], events: [{ ts: now - 700, kind: 'CHoCH', direction: 'bullish', price: 94_205, timeframe: 300 }], failed_breakouts: [] },
      '900': { timeframe: 900, trend: 'bearish', swings: [], events: [{ ts: now - 2500, kind: 'BOS', direction: 'bearish', price: 94_090, timeframe: 900 }], failed_breakouts: [] },
    },
    orderflow: {
      obi: 0.31, cvd: 18.4, cvd_slope: 2.4, aggressive_buy_vol: 41.2, aggressive_sell_vol: 22.8, rel_volume: 1.35, volume_z: 1.7, volume_spike: false, buy_pressure: 0.64,
      bid_walls: [[94_240, 18.5]], ask_walls: [[94_310, 24.1]], replenishment: { bid: 1.4, ask: 0.6 }, absorption: 'bullish', divergence: 'bullish', notes: ['Bid wall 18.5 BTC at 94,240'],
    },
    bullish, bearish,
    nearest_support: sup, nearest_resistance: res,
    nearest_support_to_strike: sup, nearest_resistance_to_strike: res,
    targets_up: [{ price: 94_311, source: 'zone', label: 'Resistance 5m' }, { price: 94_338, source: 'liquidity', label: 'Equal highs 1m' }],
    targets_down: [{ price: 94_170, source: 'zone', label: 'Support 5m' }],
  };

  const mkEval = (dir: 'UP' | 'DOWN'): ContractEvaluation => {
    const up = dir === 'UP';
    return {
      direction: dir,
      quote: { direction: dir, ts: now, bid: up ? (forced ?? fixtureVariant()) === 'holding' ? 0.086 : 0.05 : 0.93, ask: up ? 0.06 : 0.95, bid_size: up ? 340 : 410, ask_size: up ? 220 : 150, spread: 0.01 * (up ? 1 : 2), ask_depth: up ? 520 : 380, bid_depth: up ? 780 : 610 },
      fair_value: up ? 0.085 : 0.915, fair_value_low: up ? 0.07 : 0.9, fair_value_high: up ? 0.1 : 0.93,
      undervaluation: up ? 0.025 : -0.035, undervaluation_pct: up ? 0.417 : -0.037,
      reversal_score: up ? 78 : 22, opportunity_score: up ? 81.4 : 28.9,
      components: up ? { reversal: 0.78, valuation: 0.7, upside: 0.62, liquidity: 0.8, time: 0.9 } : { reversal: 0.22, valuation: 0, upside: 0, liquidity: 0.7, time: 0.9 },
      setup_type: up ? 'combined' : 'none',
      btc_target: up ? 94_311 : 94_170, target_source: up ? 'zone' : 'zone', btc_invalidation: up ? 94_160 : 94_330,
      projected_exit_bid: up ? 0.13 : 0.2, take_profit_bid: up ? 0.096 : null, stop_loss_bid: up ? 0.034 : null, effective_exit_bid: up ? 0.096 : null, quantity: up ? 78 : 13, budget: 5, stake: up ? 4.99 : 4.89, invalidation_bid: up ? 0.052 : 0.5, est_fees: up ? 0.011 : 0.03,
      net_upside: up ? 0.026 : null, net_upside_pct: up ? 0.406 : null, downside: up ? 0.016 : null, risk_reward: up ? 1.6 : null,
      qualifies: up,
      failed_gates: up ? [] : ['reversal_below_min (22 < 70)', 'undervaluation_below_min (-0.08 < 0.05)', 'net_upside_below_min', 'risk_reward_below_min'],
      explanation: up
        ? ['Bullish reversal score 78 (Strong): confirmed sell-side sweep with absorption', 'Model value 8.5¢ vs ask 6.0¢: +2.5¢ (42%) undervalued', 'Take profit at 9.7¢ (+40% net after fees); model projects 13.0¢ within 60 s', 'Stop loss at 3.5¢ (−50% after fees)', 'Net upside +2.6¢ (+41%) after fees, R:R 1.6']
        : ['Bearish reversal score 22 (Weak)', 'Ask 37¢ above model value 29¢'],
    };
  };

  const proj = (dir: 'UP' | 'DOWN'): Projection => {
    const up = dir === 'UP';
    const tgt = up ? 94_311 : 94_170;
    return {
      direction: dir, btc_target: tgt, target_source: 'zone', btc_invalidation: up ? 94_160 : 94_330,
      points: [15, 30, 60, 120].map((h, i) => ({
        horizon_s: h, btc_price: tgt, tau_s: closeTs - now - h,
        fair_value_up: up ? 0.74 + i * 0.01 : 0.18 - i * 0.01, fair_value_down: up ? 0.26 - i * 0.01 : 0.82 + i * 0.01,
        exit_bid_up: up ? 0.7 + i * 0.01 : 0.14, exit_bid_down: up ? 0.22 : 0.77 + i * 0.01,
      })),
      invalidation_value: up ? 0.47 : 0.55, invalidation_bid: up ? 0.41 : 0.5,
    };
  };

  const prices = [-100, -75, -50, -25, 0, 25, 50, 75, 100].map((d) => Math.round(PRICE + d));
  const horizons = [0, 15, 30, 60, 120];
  const cdf = (z: number) => 0.5 * (1 + Math.tanh(0.79788456 * (z + 0.044715 * z ** 3)));
  const grid = {
    prices, horizons,
    up: prices.map((pr) => horizons.map((h) => cdf((pr - STRIKE) / (45 * Math.sqrt(Math.max(1, 494 - h)) / 22)))),
    down: [] as number[][],
  };
  grid.down = grid.up.map((row) => row.map((v) => 1 - v));

  const signal: Signal = {
    id: 'sig-fixture-1', ts: now - 38, ticker: 'MOCK-KXBTC15M-FIXTURE', direction: 'UP', setup_type: 'combined', btc_price: 94_243, strike: STRIKE, tau_s: 510,
    entry_ask: 0.06, fair_value: 0.085, undervaluation: 0.025, undervaluation_pct: 0.417, bull_score: 78, bear_score: 22, reversal_score: 78, opportunity_score: 81.4,
    btc_target: 94_311, btc_invalidation: 94_160, projected_exit_bid: 0.13, take_profit_bid: 0.096, take_profit_pct: 0.4, stop_loss_bid: 0.034, stop_loss_pct: 0.5, effective_exit_bid: 0.096, quantity: 78, budget: 5, stake: 4.99, net_upside_pct: 0.406,
    invalidation_bid: 0.052, net_profit_est: 0.026, downside_est: 0.016, risk_reward: 1.6, max_hold_s: 120,
    explanation: ['Confirmed bullish sweep + CHoCH on 1m', 'Model value 2.5¢ (42%) above ask', 'Take profit at 9.7¢ (+40% net after fees); model projects 13.0¢ within 60 s', 'Stop loss at 3.5¢ (−50% after fees)'], status: 'active', exit_reason: null, exit_ts: null, config_hash: 'fixture0000',
    basis: -19.85, btc_price_brti: 94_262.4, btc_target_brti: 94_291.15, btc_invalidation_brti: 94_140.15,
  };

  const variant = forced ?? fixtureVariant();
  const exit: ExitAlert = { signal_id: 'sig-prev-1', ts: now - 400, reason: 'target_bid', detail: 'Bid 0.77 reached target bid 0.75', bid: 0.77 };
  const exitNow: ExitAlert = { signal_id: signal.id, ts: now - 6, reason: 'take_profit', detail: 'Bid 0.097 ≥ take-profit 0.097 (+40% net)', bid: 0.097 };

  const indicators = Object.fromEntries([15, 60, 300].map((tf) => [String(tf), { timeframe: tf, rsi: 52 + tf / 60, vwap: 94_190 + tf / 30, atr: tf === 60 ? 22.4 : tf === 300 ? 48 : 11, ema9: 94_240, ema21: 94_225, realized_vol_annual: 0.42, volume_z: 0.6 }]));

  return {
    ts: now, mode: 'mock',
    btc: { price: PRICE, bid: PRICE - 0.5, ask: PRICE + 0.5, mid: PRICE, ref_price: PRICE - 19.85, basis: -19.85, basis_known: true, strike_proxy: STRIKE + 19.85, ts: now },
    market: {
      ticker: 'MOCK-KXBTC15M-FIXTURE', event_ticker: 'MOCK-EVT', series_ticker: 'KXBTC15M', title: 'BTC price up in next 15 mins?', open_ts: openTs, close_ts: closeTs,
      expected_expiration_ts: closeTs + 60, strike: STRIKE, strike_type: 'greater_or_equal', status: 'active', rules_primary: '', rules_secondary: '', price_ranges: [],
      fee_type: 'quadratic', fee_multiplier: 1, settlement_window_s: 60, is_mock: true, tau_s: closeTs - now,
    },
    health: [
      { name: 'coinbase_l2', connected: true, last_msg_ts: now, latency_ms: 42, stale: false, reconnects: 0, gaps: 0, detail: '' },
      { name: 'coinbase_trades', connected: true, last_msg_ts: now, latency_ms: 38, stale: false, reconnects: 1, gaps: 0, detail: '' },
      { name: 'kalshi_market', connected: true, last_msg_ts: now - 2, latency_ms: 210, stale: false, reconnects: 0, gaps: 0, detail: '' },
      { name: 'kalshi_book', connected: true, last_msg_ts: now - 9, latency_ms: 95, stale: true, reconnects: 2, gaps: 1, detail: 'seq gap resync' },
    ],
    signals_enabled: true, disabled_reasons: [], regime: 'range',
    volatility: { sigma_per_sec: 0.0000412, annualized: 0.4231, atr_60: 22.4 },
    indicators, analysis,
    fair_value: {
      ts: now, ref_price: PRICE - 19.85, strike: STRIKE, tau_s: closeTs - now, sigma_per_sec: 0.0000412, p_up: 0.71, p_up_low: 0.64, p_up_high: 0.77, up_value: 0.71, down_value: 0.29,
      delta_up_per_100: 0.31, theta_up_per_min: -0.004, mean_settlement: PRICE - 19.85, sd_settlement: 62.3, in_averaging_window: false, observed_samples: 0, basis: -19.85, basis_known: true,
    },
    contracts: { UP: mkEval('UP'), DOWN: mkEval('DOWN') },
    projections: { UP: proj('UP'), DOWN: proj('DOWN') },
    scenario_grid: grid,
    no_trade: variant === 'notrade'
      ? { active: true, reasons: ['DOWN: overvalued by 7.9¢ < min 5.0¢', 'UP: reversal score 19 < min 70', 'DOWN: risk/reward -0.11 < min 2.00', 'DOWN: entry ask 0.974 outside [0.03, 0.90]'] }
      : { active: false, reasons: [] },
    active_signals: variant === 'signal' ? [signal] : variant === 'buy' ? [{ ...signal, ts: now - 8 }] : variant === 'holding' ? [{ ...signal, ts: now - 75 }] : variant === 'hold' ? [{ ...signal, hold_active: true, hold_since: now - 12, hold_confidence: 0.93 }] : [],
    recent_hold_events: variant === 'hold' ? [{ signal_id: signal.id, ts: now - 12, reason: 'hold_start', detail: 'Holding to settlement: 93% chance to finish in the money', bid: 0.91 }] : [], recent_exit_alerts: variant === 'exit' ? [exitNow, exit] : [exit],
    paper: {
      open_trades: variant === 'holding'
        ? [{ ...fixtureTrades(now)[0], id: 'pt-fix-holding', signal_id: signal.id, ticker: signal.ticker, direction: 'UP', qty: 78, entry_price: 0.06, entry_ts: now - 74, policy: 'full40', stop_loss_bid: 0.034, trailing: true, trailing_armed_ts: now - 20, peak_bid: 0.092, trail_bid: 0.081, trail_floor_bid: 0.061, held_to_settle: false }]
        : variant === 'buy' || variant === 'notrade' ? [] : [{ ...fixtureTrades(now)[0], signal_id: signal.id, ticker: signal.ticker }],
      metrics: fixtureMetrics(),
    },
  };
}

function fixtureTrades(now: number): PaperTrade[] {
  const mk = (i: number, dir: 'UP' | 'DOWN', pnl: number | null, status: PaperTrade['status'], reason: string | null): PaperTrade => ({
    id: `pt-${i}`, signal_id: `sig-${i}`, ticker: 'MOCK-KXBTC15M-FIXTURE', direction: dir, setup_type: i % 2 ? 'combined' : 'reversal_opportunity', opportunity_score: 78 + i,
    qty: 10, status, entry_ts: now - 3600 + i * 400, entry_price: 0.5 + i * 0.01, entry_fee: 0.12, exit_ts: status === 'closed' ? now - 3500 + i * 400 : null,
    policy: 'full40', exit_price: status === 'closed' ? 0.6 : null, exit_fee: status === 'closed' ? 0.1 : 0, pnl, exit_reason: reason, mfe: 0.12, mae: -0.04, hold_s: status === 'closed' ? 74 : null, note: '',
  });
  return [mk(0, 'UP', null, 'open', null), mk(1, 'UP', 0.78, 'closed', 'target_bid'), mk(2, 'DOWN', -0.42, 'closed', 'stop_loss'), mk(3, 'UP', 1.12, 'closed', 'target_bid'), mk(4, 'DOWN', 0, 'not_filled', null), heldWin(now)];
}

/** Example of a trade that ran to settlement in HOLD mode: bought at 6¢, finished in the money, paid $1 (+$9.36 after the 4¢ entry fee). */
function heldWin(now: number): PaperTrade {
  return {
    id: 'pt-held', signal_id: 'sig-held', ticker: 'MOCK-KXBTC15M-FIXTURE', direction: 'UP', setup_type: 'combined', opportunity_score: 84, qty: 10, status: 'closed',
    entry_ts: now - 1500, entry_price: 0.06, entry_fee: 0.04, exit_ts: now - 600, policy: 'full40', exit_price: 1, exit_fee: 0, pnl: 9.36, exit_reason: 'held_to_settlement',
    mfe: 0.94, mae: -0.01, hold_s: 900, note: 'HOLD to settlement at 93% confidence; SETTLED at expiry; no exit fee', stop_loss_bid: 0.035,
    held_to_settle: true, hold_entered_ts: now - 1300, hold_confidence_at_entry: 0.93, hold_confidence: 0.99, exits: [{ ts: now - 600, qty: 10, avg_price: 1, fee: 0, reason: 'held_to_settlement' }],
  };
}

function fixtureCompare(): PolicyCompareRow[] {
  const row = (policy: string, wins: number, losses: number, net: number, peak: number[]): PolicyCompareRow => ({
    policy, trades: wins + losses, wins, losses, win_rate: wins / (wins + losses), net_pnl: net, avg_pnl: net / (wins + losses),
    profit_factor: 1 + net, max_drawdown: 1.1, avg_hold_s: 70, max_loss_pct: 0.5, stopped_out: losses, held_count: 3, held_wins: 3, held_losses: 0, held_net_pnl: 8.9, avg_peak_gain_pct: 0.62,
    peak_ge_40: peak[0], peak_ge_60: peak[1], peak_ge_80: peak[2], peak_ge_100: peak[3],
  });
  return [
    row('full40', 8, 3, 2.9, [0.73, 0.55, 0.36, 0.27]),
    row('full60', 6, 5, 3.4, [0.73, 0.55, 0.36, 0.27]),
    row('full80', 4, 7, 2.1, [0.73, 0.55, 0.36, 0.27]),
    row('trim40_run80', 7, 4, 3.8, [0.73, 0.55, 0.36, 0.27]),
  ];
}

function fixtureMetrics(): Record<string, unknown> {
  return {
    total_signals: 14, executable_trades: 11, wins: 7, losses: 4, win_rate: 0.636, net_pnl: 4.82, avg_win: 0.93, avg_loss: -0.41, profit_factor: 3.97,
    max_drawdown: -1.1, avg_hold_s: 82, avg_mfe: 0.11, avg_mae: -0.05, primary_policy: 'full40',
    by_setup_type: { combined: { trades: 6, wins: 5, win_rate: 0.83, net_pnl: 3.9 }, reversal_opportunity: { trades: 5, wins: 2, win_rate: 0.4, net_pnl: 0.92 } },
    by_score_bucket: { '75-80': { trades: 4, win_rate: 0.5, net_pnl: 0.7 }, '80-85': { trades: 4, win_rate: 0.75, net_pnl: 2.1 }, '85-90': { trades: 2, win_rate: 1, net_pnl: 1.5 }, '90-100': { trades: 1, win_rate: 1, net_pnl: 0.52 } },
  };
}

export const fixtureState = buildState;

export const fixtureApi = {
  state: async () => buildState(),
  candles: async (tf: number, limit = 500) => fixtureCandles(tf, limit),
  config: async (): Promise<Record<string, any>> => ({
    scanner: {
      weights: { reversal: 0.4, valuation: 0.3, upside: 0.15, liquidity: 0.1, time: 0.05 },
      min_reversal_score: 70, min_opportunity_score: 75, min_undervaluation: 0.05, min_net_upside: 0.05, max_spread: 0.03, min_risk_reward: 2,
      min_time_remaining_s: 180, max_hold_s: 120, min_entry_price: 0.03, max_entry_price: 0.9, contracts_per_trade: 10, signal_cooldown_s: 90,
    },
    reversal: {
      weights: { sweep: 25, sr: 15, structure: 15, orderflow: 15, volume_absorption: 10, fvg: 10, momentum: 10 },
      enabled: { sweep: true, sr: true, structure: true, orderflow: true, volume_absorption: true, fvg: true, momentum: false },
    },
    paper: { enabled: true, execution_delay_ms: 500, sizing_mode: 'dollars', dollars_per_trade: 5, quantity: 10, max_entry_slippage: 0.01, allow_partial: true },
    alerts: { desktop: true, audio: true },
  }),
  putConfig: async (patch: Record<string, unknown>): Promise<Record<string, any>> => {
    const s = (patch as { scanner?: { min_reversal_score?: number } }).scanner;
    if (s && typeof s.min_reversal_score === 'number' && s.min_reversal_score > 100) {
            throw new ApiError('scanner.min_reversal_score: must be <= 100 (fixture validation)', 422);
    }
    return fixtureApi.config();
  },
  signals: async (): Promise<Signal[]> => {
    const now = nowS();
    const s = buildState('signal').active_signals[0];
    const mk = (i: number, status: Signal['status'], reason: string | null): Signal => ({ ...s, id: `sig-h-${i}`, ts: now - 600 * (i + 1), status, exit_reason: reason, exit_ts: reason ? now - 600 * (i + 1) + 70 : null, direction: i % 3 === 2 ? 'DOWN' : 'UP', opportunity_score: 76 + i * 2 });
    return [s, mk(0, 'exited', 'target_bid'), mk(1, 'exited', 'invalidation'), mk(2, 'expired', 'expiry'), mk(3, 'exited', 'max_hold')];
  },
  exitAlerts: async (): Promise<ExitAlert[]> => buildState().recent_exit_alerts,
  paperTrades: async (): Promise<PaperTrade[]> => fixtureTrades(nowS()),
  paperMetrics: async () => fixtureMetrics(),
  paperCompare: async (): Promise<PolicyCompareRow[]> => fixtureCompare(),
  scenario: async (btc_price: number, horizon_s: number): Promise<ScenarioResult> => {
    const cdf = (z: number) => 0.5 * (1 + Math.tanh(0.79788456 * (z + 0.044715 * z ** 3)));
    const sd = 45 + horizon_s * 0.1;
    const up = cdf((btc_price - 19.85 - STRIKE) / sd);
    return { btc_price, horizon_s, tau_after_s: Math.max(0, 494 - horizon_s), up_value: up, down_value: 1 - up, up_low: Math.max(0, up - 0.06), up_high: Math.min(1, up + 0.06), mean: btc_price - 19.85, sd };
  },
};
