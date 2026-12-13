import { DASH, isNum } from '../../format';
import type { ConnStatus, ExitAlert, Signal, StateSnapshot } from '../../types';

/** Whole dollars, e.g. $99,536 */
export function usd0(x: unknown): string {
  return isNum(x) ? `${x < 0 ? '-' : ''}$${Math.abs(Math.round(x)).toLocaleString('en-US')}` : DASH;
}

/** Kalshi dollars (0-1) -> whole cents; one decimal below 10¢ (6.0¢, 9.7¢) because ticks are 0.1¢ there. */
export function cents(x: unknown): string {
  if (!isNum(x)) return DASH;
  const c = x * 100;
  if (Math.abs(c) < 10) return `${c.toFixed(1)}¢`;
  return `${Math.round(c)}¢`;
}

export function pct0(x: unknown, signed = false): string {
  if (!isNum(x)) return DASH;
  const p = Math.round(x * 100);
  return `${signed ? (p >= 0 ? '+' : '−') : ''}${Math.abs(p)}%`;
}

export function centsSigned(x: unknown): string {
  if (!isNum(x)) return DASH;
  const c = x * 100;
  const s = cents(Math.abs(x));
  return `${c >= 0 ? '+' : '−'}${s}`;
}

export function usdSigned(x: unknown): string {
  if (!isNum(x)) return DASH;
  return `${x >= 0 ? '+' : '−'}$${Math.abs(x).toFixed(2)}`;
}

export function mmss(sec: number | null | undefined): string {
  if (!isNum(sec)) return DASH;
  const s = Math.max(0, Math.floor(sec));
  return `${Math.floor(s / 60)}:${(s % 60).toString().padStart(2, '0')}`;
}

export function clock(ts: number): string {
  return new Date(ts * 1000).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', hour12: false });
}

const FEED_NAME: Record<string, string> = {
  coinbase_l2: 'Coinbase order book',
  coinbase_trades: 'Coinbase trades',
  kalshi_market: 'Kalshi market data',
  kalshi_book: 'Kalshi order book',
  brti: 'BTC index feed',
};

export type StatusKind = 'live' | 'delayed' | 'problem' | 'connecting';
export interface FeedStatus {
  kind: StatusKind;
  label: string;
  details: string[];
}

const HIGH_LATENCY_MS = 2500;

export function feedStatus(state: StateSnapshot | null, conn: ConnStatus): FeedStatus {
  if (!state) {
    return conn === 'closed'
      ? { kind: 'problem', label: 'Data problem', details: ['Cannot reach the backend — retrying…'] }
      : { kind: 'connecting', label: 'Connecting…', details: ['Waiting for the first update from the backend.'] };
  }
  if (!state.signals_enabled) {
    const d = state.disabled_reasons?.length ? state.disabled_reasons : ['Signals are switched off until the data is reliable again.'];
    return { kind: 'problem', label: 'Data problem', details: ['Signals are switched off:', ...d] };
  }
  const details: string[] = [];
  if (conn === 'closed') details.push('Lost the live connection to the backend — retrying…');
  for (const h of state.health ?? []) {
    const name = FEED_NAME[h.name] ?? h.name;
    if (!h.connected) details.push(`${name}: disconnected`);
    else if (h.stale) details.push(`${name}: no recent updates`);
    else if (isNum(h.latency_ms) && h.latency_ms > HIGH_LATENCY_MS) details.push(`${name}: slow (${(h.latency_ms / 1000).toFixed(1)} s behind)`);
  }
  if (state.btc?.price_source && state.btc.price_source !== 'brti_official') details.push('Official BRTI price unavailable: signals are off (no estimate is used).');
  if (details.length) return { kind: 'delayed', label: 'Delayed', details };
  return { kind: 'live', label: 'Live', details: ['All data feeds are healthy and signals are on.'] };
}

/** Signal levels in BRTI terms (already official BRTI prices; basis is always 0). */
export function signalLevels(sig: Signal | null | undefined, basis: number): { target: number | null; stop: number | null } {
  if (!sig) return { target: null, stop: null };
  const conv = (brti: number | null | undefined, proxy: number | null | undefined) =>
    isNum(brti) ? brti : isNum(proxy) ? proxy + (isNum(sig.basis) ? sig.basis : basis) : null;
  return { target: conv(sig.btc_target_brti, sig.btc_target), stop: conv(sig.btc_invalidation_brti, sig.btc_invalidation) };
}

/** Most recent exit alert that is still fresh and not superseded by a newer signal. */
export function freshExit(state: StateSnapshot | null, exitEvents: ExitAlert[], now: number, maxAgeS = 180): ExitAlert | null {
  const all = [...exitEvents, ...(state?.recent_exit_alerts ?? [])];
  let best: ExitAlert | null = null;
  for (const a of all) {
    if (!a || !isNum(a.ts)) continue;
    if (now - a.ts > maxAgeS || a.ts > now + 5) continue;
    if (!best || a.ts > best.ts) best = a;
  }
  if (!best) return null;
  const newer = (state?.active_signals ?? []).some((s) => s.ts > best!.ts);
  return newer ? null : best;
}
