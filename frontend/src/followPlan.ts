// Pure logic for the Simple view's "one big state" action area (WAIT / BUY / HOLDING / SELL NOW).
// Deliberately free of runtime imports (type-only imports are erased) so it can be unit-tested with plain `node --test`.
import type { Direction, ExitAlert, PaperTrade, Signal, StateSnapshot } from './types';

/** Extra cents added to the signal's ask to get "pay at most" (the user's allowed slippage). Change it here. */
export const BUY_BUFFER_CENTS = 2;
/** Dollars the user stakes per trade on Robinhood (used for "suggested contracts"). */
export const FOLLOW_BUDGET_USD = 5;
/** A signal older than this is "stale": the move may be gone, do not chase. */
export const STALE_AFTER_S = 20;
/** A SELL NOW banner is never hidden by anything else for at least this long (unless dismissed). */
export const SELL_NOW_MIN_VISIBLE_S = 60;
/** ...and is dropped automatically after this long (unless dismissed earlier). */
export const SELL_NOW_MAX_AGE_S = 180;
/** Alerts (sound / desktop) only fire for events at most this old, so a page reload does not replay history. */
export const ALERT_MAX_AGE_S = 120;
/** Paper-exit policy whose position the user is mirroring (backend `paper.primary_policy`). */
export const DEFAULT_PRIMARY_POLICY = 'full40';
/** Fallback hard stop when the signal carries none: sell if the bid falls to this fraction of the entry price. */
export const STOP_FALLBACK_FRACTION = 0.5;
/** Local time zone for display: fixed UTC-6 ("Etc/GMT+6" means UTC-6). */
export const LOCAL_TZ = 'Etc/GMT+6';
export const ET_TZ = 'America/New_York';

/** Trade closes that are not an instruction to sell (the contract just settles). */
const NO_SELL_REASONS = new Set(['held_to_settlement', 'expiry_settlement', 'settled_no_exit', 'hold_start', 'hold_end']);

const isNum = (x: unknown): x is number => typeof x === 'number' && Number.isFinite(x);
const r3 = (x: number) => Math.round(x * 1000) / 1000;

export function fmtClock(ts: number, tz: string): string {
  return new Intl.DateTimeFormat('en-US', { timeZone: tz, hour: 'numeric', minute: '2-digit', hour12: true })
    .format(new Date(ts * 1000))
    .replace(/[  ]/g, ' ')
    .toLowerCase();
}

export function fmtStrike(x: number | null | undefined): string {
  return isNum(x) ? `$${x.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}` : '—';
}

export interface BuyPlan {
  signalId: string;
  direction: Direction;
  side: 'YES' | 'NO';
  headline: string; // "BUY UP (YES)"
  ticker: string;
  closeTs: number;
  closeLocal: string; // "7:15 pm"
  closeEt: string; // "8:15 pm"
  strike: number | null;
  /** "BTC finishes ≥ $94,230.55 at 8:15 pm ET" */
  contractLine: string;
  ask: number;
  /** pay at most (dollars 0-1) = ask + BUY_BUFFER_CENTS */
  maxPay: number;
  /** skip when the price is above this (== maxPay) */
  skipAbove: number;
  contracts: number;
  budget: number;
  takeProfit: number | null;
  stop: number | null;
  stopDerived: boolean;
  ageS: number;
  stale: boolean;
}

export function sideOf(d: Direction): 'YES' | 'NO' {
  return d === 'UP' ? 'YES' : 'NO';
}

export function buildBuyPlan(s: Signal, now: number, opts: { buffer?: number; budget?: number } = {}): BuyPlan {
  const buffer = (opts.buffer ?? BUY_BUFFER_CENTS) / 100;
  const budget = opts.budget ?? FOLLOW_BUDGET_USD;
  const maxPay = Math.min(0.99, r3(s.entry_ask + buffer));
  const contracts = maxPay > 0 ? Math.floor(budget / maxPay + 1e-9) : 0;
  const closeTs = s.ts + s.tau_s; // market close = signal time + time left at signal time
  const closeEt = fmtClock(closeTs, ET_TZ);
  const up = s.direction === 'UP';
  const strikeTxt = fmtStrike(s.strike);
  const tp = [s.take_profit_bid, s.effective_exit_bid, s.projected_exit_bid].find(isNum) ?? null;
  const derivedStop = Math.floor(s.entry_ask * STOP_FALLBACK_FRACTION * 1000) / 1000;
  const haveStop = isNum(s.stop_loss_bid) && s.stop_loss_bid > 0 && s.stop_loss_bid < s.entry_ask;
  return {
    signalId: s.id,
    direction: s.direction,
    side: sideOf(s.direction),
    headline: `BUY ${s.direction} (${sideOf(s.direction)})`,
    ticker: s.ticker,
    closeTs,
    closeLocal: fmtClock(closeTs, LOCAL_TZ),
    closeEt,
    strike: isNum(s.strike) ? s.strike : null,
    contractLine: `BTC finishes ${up ? '≥' : 'below'} ${strikeTxt} at ${closeEt} ET`,
    ask: s.entry_ask,
    maxPay,
    skipAbove: maxPay,
    contracts,
    budget,
    takeProfit: tp,
    stop: haveStop ? (s.stop_loss_bid as number) : derivedStop,
    stopDerived: !haveStop,
    ageS: Math.max(0, now - s.ts),
    stale: now - s.ts > STALE_AFTER_S,
  };
}

export interface HoldingPlan {
  signalId: string;
  tradeId: string;
  direction: Direction;
  qty: number;
  entry: number | null;
  bid: number | null;
  pnlCents: number | null;
  pnlPct: number | null;
  takeProfit: number | null;
  stop: number | null;
  /** cents until the bid reaches the take-profit / is above the stop */
  toTpCents: number | null;
  toStopCents: number | null;
  trailing: boolean;
  trailBid: number | null;
  peakBid: number | null;
  breakevenStop: number | null;
  holdToSettle: boolean;
  closeTs: number | null;
}

/** Open paper position to mirror: prefers the one for `signalId`, then the primary policy, then any. */
export function pickOpenTrade(state: StateSnapshot | null, signalId: string | null, primaryPolicy: string): PaperTrade | null {
  const open = (state?.paper?.open_trades ?? []).filter((t) => t && t.status === 'open');
  if (!open.length) return null;
  const isPrimary = (t: PaperTrade) => !t.policy || t.policy === primaryPolicy || t.policy === 'default';
  const rank = (t: PaperTrade) => (signalId && t.signal_id === signalId ? 0 : 2) + (isPrimary(t) ? 0 : 1);
  return [...open].sort((a, b) => rank(a) - rank(b))[0];
}

export function buildHoldingPlan(t: PaperTrade, sig: Signal | null, state: StateSnapshot | null): HoldingPlan {
  const bid = state?.contracts?.[t.direction]?.quote?.bid;
  const entry = isNum(t.entry_price) ? t.entry_price : null;
  const bidN = isNum(bid) ? bid : null;
  const tp = [sig?.take_profit_bid, sig?.effective_exit_bid].find(isNum) ?? null;
  const stop = isNum(t.stop_loss_bid) ? t.stop_loss_bid : isNum(sig?.stop_loss_bid) ? (sig?.stop_loss_bid as number) : entry !== null ? Math.floor(entry * STOP_FALLBACK_FRACTION * 1000) / 1000 : null;
  const d = bidN !== null && entry !== null ? bidN - entry : null;
  return {
    signalId: t.signal_id,
    tradeId: t.id,
    direction: t.direction,
    qty: t.qty,
    entry,
    bid: bidN,
    pnlCents: d === null ? null : d * 100,
    pnlPct: d === null || !entry ? null : d / entry,
    takeProfit: tp,
    stop,
    toTpCents: tp !== null && bidN !== null ? (tp - bidN) * 100 : null,
    toStopCents: stop !== null && bidN !== null ? (bidN - stop) * 100 : null,
    trailing: Boolean(t.trailing),
    trailBid: isNum(t.trail_bid) ? t.trail_bid : null,
    peakBid: isNum(t.peak_bid) ? t.peak_bid : null,
    breakevenStop: isNum(t.breakeven_stop_bid) ? t.breakeven_stop_bid : null,
    holdToSettle: Boolean(t.held_to_settle || sig?.hold_active),
    closeTs: sig ? sig.ts + sig.tau_s : state?.market && state.market.ticker === t.ticker ? state.market.close_ts : null,
  };
}

export interface SellEvent {
  signalId: string;
  ts: number;
  reason: string;
  detail: string;
  bid: number | null;
}

/** Latest "sell your position" instruction: an exit alert, or a closed paper trade (primary policy), within SELL_NOW_MAX_AGE_S. */
export function findSellEvent(
  state: StateSnapshot | null,
  exitEvents: ExitAlert[],
  tradeEvents: Record<string, PaperTrade> | PaperTrade[],
  now: number,
  primaryPolicy = DEFAULT_PRIMARY_POLICY,
): SellEvent | null {
  const bySignal = new Map<string, SellEvent>();
  const add = (e: SellEvent) => {
    if (now - e.ts > SELL_NOW_MAX_AGE_S || e.ts > now + 5) return;
    const prev = bySignal.get(e.signalId);
    // keep the earliest event per signal (alert + trade close of the same exit must not look like two sells)
    if (!prev || e.ts < prev.ts || (e.ts === prev.ts && prev.bid === null)) bySignal.set(e.signalId, e);
  };
  for (const a of [...exitEvents, ...(state?.recent_exit_alerts ?? [])]) {
    if (!a || !isNum(a.ts) || NO_SELL_REASONS.has(a.reason)) continue;
    add({ signalId: a.signal_id, ts: a.ts, reason: a.reason, detail: a.detail ?? '', bid: isNum(a.bid) ? a.bid : null });
  }
  const trades = Array.isArray(tradeEvents) ? tradeEvents : Object.values(tradeEvents ?? {});
  for (const t of trades) {
    if (!t || t.status !== 'closed' || !isNum(t.exit_ts)) continue;
    if (t.policy && t.policy !== primaryPolicy && t.policy !== 'default') continue;
    const reason = t.exit_reason ?? 'closed';
    if (NO_SELL_REASONS.has(reason) || t.held_to_settle) continue;
    add({ signalId: t.signal_id, ts: t.exit_ts, reason, detail: t.note ?? '', bid: isNum(t.exit_price) ? t.exit_price : null });
  }
  let best: SellEvent | null = null;
  for (const e of bySignal.values()) if (!best || e.ts > best.ts) best = e;
  return best;
}

export type FollowMode =
  | { kind: 'sellnow'; sell: SellEvent; signal: Signal | null }
  | { kind: 'buy'; buy: BuyPlan; signal: Signal }
  | { kind: 'holding'; hold: HoldingPlan; signal: Signal | null }
  | { kind: 'wait' };

export interface DeriveInput {
  state: StateSnapshot | null;
  exitEvents: ExitAlert[];
  tradeEvents: Record<string, PaperTrade> | PaperTrade[];
  signalEvents: Signal[];
  now: number;
  /** signal ids whose SELL NOW banner the user dismissed */
  dismissed: ReadonlySet<string>;
  primaryPolicy?: string;
}

/** Exactly one state at any moment. Priority: SELL NOW > BUY (fresh) > HOLDING > BUY (stale) > WAIT. */
export function deriveFollowMode(i: DeriveInput): FollowMode {
  const policy = i.primaryPolicy ?? DEFAULT_PRIMARY_POLICY;
  const active = i.state?.active_signals?.[0] ?? null;
  const sell = findSellEvent(i.state, i.exitEvents, i.tradeEvents, i.now, policy);
  const findSig = (id: string) => [...(i.state?.active_signals ?? []), ...i.signalEvents].find((s) => s.id === id) ?? null;

  if (sell && !i.dismissed.has(sell.signalId)) {
    // A newer signal only pre-empts the sell banner after it has been up for the minimum time.
    const superseded = active !== null && active.ts > sell.ts && i.now - sell.ts > SELL_NOW_MIN_VISIBLE_S;
    if (!superseded) return { kind: 'sellnow', sell, signal: findSig(sell.signalId) };
  }

  const trade = pickOpenTrade(i.state, active?.id ?? null, policy);
  if (active) {
    const buy = buildBuyPlan(active, i.now);
    const sameOrNone = !trade || trade.signal_id === active.id;
    // The paper position opens ~1 s after the signal; keep showing BUY until the entry window has passed.
    if (!buy.stale && sameOrNone) return { kind: 'buy', buy, signal: active };
  }
  if (trade) return { kind: 'holding', hold: buildHoldingPlan(trade, findSig(trade.signal_id), i.state), signal: findSig(trade.signal_id) };
  if (active) return { kind: 'buy', buy: buildBuyPlan(active, i.now), signal: active };
  return { kind: 'wait' };
}

/** One-line instructions for desktop notifications. */
export function buyNotificationText(b: BuyPlan, fmtC: (x: number | null) => string): string {
  return `${b.headline}: pay at most ${fmtC(b.maxPay)}, sell at ${fmtC(b.takeProfit)}, hard stop ${fmtC(b.stop)} (${b.closeEt} ET market)`;
}

/** Alert key for a mode, or null when nothing should alert (stale buys / old events never alert). */
export function alertKeyFor(m: FollowMode, now: number): string | null {
  if (m.kind === 'buy' && !m.buy.stale) return `buy:${m.buy.signalId}`;
  if (m.kind === 'sellnow' && now - m.sell.ts <= ALERT_MAX_AGE_S) return `sell:${m.sell.signalId}`;
  return null;
}
