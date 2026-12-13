import { fixtureApi } from './mock/sampleState';
import type { CandlesResponse, ExitAlert, PaperTrade, PolicyCompareRow, ScenarioResult, Signal, StateSnapshot } from './types';

import { ApiError } from './errors';
export { ApiError };

async function req<T>(url: string, init?: RequestInit): Promise<T> {
  const res = await fetch(url, init);
  let body: unknown = null;
  const text = await res.text();
  try {
    body = text ? JSON.parse(text) : null;
  } catch {
    body = text;
  }
  if (!res.ok) {
    const detail = (body as { detail?: unknown } | null)?.detail;
    throw new ApiError(
      typeof detail === 'string' ? detail : detail ? JSON.stringify(detail) : `HTTP ${res.status}`,
      res.status,
      body,
    );
  }
  return body as T;
}

const realApi = {
  state: () => req<StateSnapshot>('api/state'),
  candles: (tf: number, limit = 500, source: 'brti' | 'coinbase' = 'brti') =>
    req<CandlesResponse>(`api/candles?tf=${tf}&limit=${limit}&source=${source}`),
  config: () => req<Record<string, any>>('api/config'),
  putConfig: (patch: Record<string, unknown>) =>
    req<Record<string, any>>('api/config', {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(patch),
    }),
  signals: (limit = 200) => req<Signal[] | { signals: Signal[] }>(`api/signals?limit=${limit}`),
  exitAlerts: (limit = 200) => req<ExitAlert[] | { exit_alerts: ExitAlert[] }>(`api/exit_alerts?limit=${limit}`),
  paperTrades: () => req<PaperTrade[] | { trades: PaperTrade[] }>('api/paper/trades'),
  paperCompare: () => req<PolicyCompareRow[]>('api/paper/compare'),
  paperMetrics: () => req<Record<string, any>>('api/paper/metrics'),
  scenario: (btc_price: number, horizon_s: number) =>
    req<ScenarioResult>('api/scenario', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ btc_price, horizon_s }),
    }),
};

export const FIXTURE: boolean = (() => {
  try {
    return new URLSearchParams(window.location.search).has('fixture');
  } catch {
    return false;
  }
})();

export const api: typeof realApi = FIXTURE ? (fixtureApi as unknown as typeof realApi) : realApi;

/** Accept either a bare array or an object wrapping it. */
export function unwrapList<T>(x: unknown, key: string): T[] {
  if (Array.isArray(x)) return x as T[];
  if (x && typeof x === 'object') {
    const v = (x as Record<string, unknown>)[key];
    if (Array.isArray(v)) return v as T[];
  }
  return [];
}
