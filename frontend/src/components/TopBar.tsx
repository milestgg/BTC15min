import { FIXTURE } from '../api';
import { DASH, fmtBtc, fmtMmss, fmtNum, fmtPct, isNum, titleCase } from '../format';
import { useNow } from '../useLiveState';
import type { ConnStatus, FeedHealth, StateSnapshot } from '../types';
import { Dot } from './ui';
import { ViewToggle, type ViewMode } from './simple/SimpleHeader';

const FEED_LABEL: Record<string, string> = {
  coinbase_l2: 'CB L2',
  coinbase_trades: 'CB Trades',
  kalshi_market: 'Kalshi Mkt',
  kalshi_book: 'Kalshi Book',
  brti: 'BRTI',
};

function feedTitle(h: FeedHealth): string {
  const lat = isNum(h.latency_ms) ? `${h.latency_ms.toFixed(0)} ms` : 'n/a';
  return `${h.name}\nlatency: ${lat}\nconnected: ${h.connected}\nreconnects: ${h.reconnects}  gaps: ${h.gaps}${h.detail ? `\n${h.detail}` : ''}`;
}

export function TopBar({ state, conn, onSettings, view, onView }: { state: StateSnapshot | null; conn: ConnStatus; onSettings: () => void; view?: ViewMode; onView?: (v: ViewMode) => void }) {
  const now = useNow(250);
  const m = state?.market ?? null;
  const tau = m ? m.close_ts - now : null;
  const btc = state?.btc;
  const vol = state?.volatility;
  const connKind = conn === 'open' ? 'ok' : conn === 'connecting' ? 'warn' : conn === 'fixture' ? 'warn' : 'bad';
  const official = !!btc?.brti_spot_official;
  const tauClass = isNum(tau) && tau < 60 ? 'neg' : isNum(tau) && tau < 180 ? 'amber' : '';

  return (
    <>
      <header className="topbar">
        <div
          className="tb-cell"
          title={official
            ? `Official raw BRTI print (CF Benchmarks index Kalshi settles on), delivered via Kalshi's cfbenchmarks_value WebSocket${btc?.brti_mock ? ' (MOCK)' : ''}. Every candle, level, target, fair value and exit check uses this price.`
            : 'Official BRTI price unavailable: the raw per-second print (Kalshi WS cfbenchmarks_value, needs a Kalshi API key) is missing or older than 3 s. Signals are disabled; no Coinbase- or average-derived price is substituted.'}
        >
          <span className="tb-label">BRTI (CF Benchmarks via Kalshi){btc?.brti_mock ? ' · MOCK' : ''}</span>
          <span className="tb-value big">{official && isNum(btc?.brti_spot) ? `$${fmtBtc(btc?.brti_spot)}` : DASH}</span>
          <span className="tb-sub">
            {official
              ? <>raw 1 s print · 60s avg (check) {isNum(btc?.brti_avg60) ? fmtBtc(btc?.brti_avg60) : DASH}</>
              : <span className="neg">Official BRTI price unavailable</span>}
          </span>
        </div>
        <div className="tb-cell" title="Coinbase BTC-USD mid: flow data only (trade volume, CVD, order book). Never used as a price for any decision and not the settlement index.">
          <span className="tb-label">Coinbase</span>
          <span className="tb-value" style={{ fontSize: 13 }}>{isNum(btc?.coinbase_price) ? `$${fmtBtc(btc?.coinbase_price)}` : DASH}</span>
          <span className="tb-sub">
            {official && isNum(btc?.coinbase_price) && isNum(btc?.brti_spot) ? <>flow only · {btc!.brti_spot! - btc!.coinbase_price! >= 0 ? '+' : ''}{(btc!.brti_spot! - btc!.coinbase_price!).toFixed(2)} vs BRTI</> : 'flow only'}
          </span>
        </div>
        <div className="tb-cell" title="Kalshi floor_strike (official): average of the 60 one-second BRTI values before the market opened. YES (UP) iff the average of the 60 BRTI values before close is at or above it.">
          <span className="tb-label">Strike (official)</span>
          <span className="tb-value" style={{ color: 'var(--blue)' }}>{isNum(m?.strike) ? `$${fmtBtc(m?.strike)}` : DASH}</span>
          <span className="tb-sub">
            {isNum(m?.strike) && isNum(btc?.price) ? `BRTI ${btc!.price! - m!.strike! >= 0 ? '+' : ''}${(btc!.price! - m!.strike!).toFixed(2)} vs strike` : '≥ strike = UP'}
          </span>
        </div>
        {isNum(m?.settlement_avg_so_far) && (
          <div className="tb-cell" title="Partial settlement average: mean of the official raw BRTI prints already inside the final 60 s window. The final value is the 60-second average before close.">
            <span className="tb-label">Settlement avg so far</span>
            <span className={`tb-value ${isNum(m?.strike) && m!.settlement_avg_so_far! >= m!.strike! ? 'pos' : 'neg'}`}>${fmtBtc(m?.settlement_avg_so_far)}</span>
            <span className="tb-sub">{m?.settlement_avg_so_far_n}/60 s · proj {isNum(m?.settlement_projected) ? fmtBtc(m?.settlement_projected) : DASH}</span>
          </div>
        )}
        {isNum(m?.settlement_official) && (
          <div className="tb-cell" title={`Official settlement value (${m?.settlement_official_source})`}>
            <span className="tb-label">Settled (official)</span>
            <span className="tb-value">${fmtBtc(m?.settlement_official)}</span>
            <span className="tb-sub">{m?.settlement_result ? `Kalshi: ${m.settlement_result.toUpperCase()}` : (isNum(m?.strike) && m!.settlement_official! >= m!.strike! ? 'UP (calc.)' : 'DOWN (calc.)')}</span>
          </div>
        )}
        <div className="tb-cell">
          <span className="tb-label">Time to close</span>
          <span className={`tb-value big ${tauClass}`}>{fmtMmss(tau)}</span>
          <span className="tb-sub">{m?.ticker ?? DASH}</span>
        </div>
        <div className="tb-cell">
          <span className="tb-label">Regime</span>
          <span className="tb-value" style={{ fontSize: 13 }}>{state?.regime ? titleCase(state.regime) : DASH}</span>
        </div>
        <div className="tb-cell">
          <span className="tb-label">Volatility</span>
          <span className="tb-value" style={{ fontSize: 13 }}>{isNum(vol?.annualized) ? fmtPct(vol?.annualized, 1) : DASH} <span className="muted small">ann.</span></span>
          <span className="tb-sub">{isNum(vol?.sigma_per_sec) ? `${fmtNum(vol!.sigma_per_sec! * 1e4, 2)} bps/√s` : DASH}</span>
        </div>
        <div className="tb-cell">
          <span className="tb-label">Feeds</span>
          <div className="dots">
            <span className="dotitem" title={`WebSocket: ${conn}`}><Dot kind={connKind} />API/WS</span>
            {(state?.health ?? []).map((h) => (
              <span key={h.name} className="dotitem" title={feedTitle(h)}>
                <Dot kind={h.stale || !h.connected ? 'bad' : 'ok'} />
                {FEED_LABEL[h.name] ?? h.name}
                {isNum(h.latency_ms) && <span className="faint">{h.latency_ms.toFixed(0)}ms</span>}
              </span>
            ))}
          </div>
        </div>
        <div className="spacer" />
        <div className="tb-cell" style={{ flexDirection: 'row', alignItems: 'center', gap: 8, borderRight: 0 }}>
          {FIXTURE && <span className="badge fixture" title="Rendering the built-in sample fixture (?fixture=1). Not real data.">FIXTURE DATA</span>}
          {state?.mode === 'mock' && <span className="badge mock" title="Backend is generating synthetic market data">MOCK DATA</span>}
          {state?.mode === 'live' && <span className="badge green">LIVE</span>}
          {view && onView && <ViewToggle view={view} onChange={onView} />}
          <button className="iconbtn" onClick={onSettings}>⚙ Settings</button>
        </div>
      </header>
      {state && !state.signals_enabled && (
        <div className="banner">
          SIGNALS DISABLED{state.disabled_reasons?.length ? ': ' + state.disabled_reasons.join(' · ') : ''}
        </div>
      )}
      {state && !!state.warnings?.length && (
        <div className="banner info">{state.warnings.join(' · ')}</div>
      )}
      {!state && (
        <div className="banner info">
          {conn === 'closed' ? 'Backend unreachable — retrying…' : 'Connecting to backend…'} (use ?fixture=1 to preview with sample data)
        </div>
      )}
    </>
  );
}
