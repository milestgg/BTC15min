export const DASH = '—';

export function isNum(x: unknown): x is number {
  return typeof x === 'number' && Number.isFinite(x);
}

export function fmtNum(x: unknown, dp = 2): string {
  return isNum(x) ? x.toLocaleString('en-US', { minimumFractionDigits: dp, maximumFractionDigits: dp }) : DASH;
}

export function fmtUsd(x: unknown, dp = 2): string {
  return isNum(x) ? `${x < 0 ? '-' : ''}$${Math.abs(x).toLocaleString('en-US', { minimumFractionDigits: dp, maximumFractionDigits: dp })}` : DASH;
}

/** Signed dollar, e.g. +$0.12 */
export function fmtSignedUsd(x: unknown, dp = 2): string {
  if (!isNum(x)) return DASH;
  return `${x >= 0 ? '+' : '-'}$${Math.abs(x).toFixed(dp)}`;
}

/** Kalshi dollars (0-1) -> cents, e.g. 0.24 -> "24¢" ; sub-cent ticks keep one decimal. */
export function fmtCents(x: unknown): string {
  if (!isNum(x)) return DASH;
  const c = x * 100;
  const r = Math.round(c);
  return Math.abs(c - r) < 0.05 ? `${r}¢` : `${c.toFixed(1)}¢`;
}

export function fmtCentsSigned(x: unknown): string {
  if (!isNum(x)) return DASH;
  const c = x * 100;
  return `${c >= 0 ? '+' : '−'}${Math.abs(c).toFixed(1)}¢`;
}

export function fmtPct(x: unknown, dp = 1): string {
  return isNum(x) ? `${(x * 100).toFixed(dp)}%` : DASH;
}

export function fmtBtc(x: unknown, dp = 2): string {
  return isNum(x) ? x.toLocaleString('en-US', { minimumFractionDigits: dp, maximumFractionDigits: dp }) : DASH;
}

export function fmtScore(x: unknown): string {
  return isNum(x) ? x.toFixed(0) : DASH;
}

export function fmtMmss(sec: number | null | undefined): string {
  if (!isNum(sec)) return DASH;
  const s = Math.max(0, Math.floor(sec));
  return `${Math.floor(s / 60).toString().padStart(2, '0')}:${(s % 60).toString().padStart(2, '0')}`;
}

export function fmtDur(sec: number | null | undefined): string {
  if (!isNum(sec)) return DASH;
  const s = Math.max(0, Math.round(sec));
  if (s < 60) return `${s}s`;
  return `${Math.floor(s / 60)}m ${(s % 60).toString().padStart(2, '0')}s`;
}

export function fmtTime(ts: number | null | undefined): string {
  if (!isNum(ts)) return DASH;
  return new Date(ts * 1000).toLocaleTimeString('en-GB', { hour12: false });
}

export function fmtDateTime(ts: number | null | undefined): string {
  if (!isNum(ts)) return DASH;
  const d = new Date(ts * 1000);
  return `${d.toLocaleDateString('en-GB', { day: '2-digit', month: 'short' })} ${d.toLocaleTimeString('en-GB', { hour12: false })}`;
}

export function tfLabel(tf: number): string {
  if (tf >= 60 && tf % 60 === 0) return `${tf / 60}m`;
  return `${tf}s`;
}

export function titleCase(s: string): string {
  return s.replace(/_/g, ' ').replace(/\b\w/g, (c) => c.toUpperCase());
}

export function clamp(x: number, lo: number, hi: number): number {
  return Math.min(hi, Math.max(lo, x));
}

export function pnlClass(x: unknown): string {
  return isNum(x) ? (x > 0 ? 'pos' : x < 0 ? 'neg' : '') : 'muted';
}

export function dirClass(d: string | null | undefined): string {
  return d === 'UP' || d === 'bullish' ? 'pos' : d === 'DOWN' || d === 'bearish' ? 'neg' : '';
}
