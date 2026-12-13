import { FIXTURE } from '../../api';
import { DASH, clamp, isNum } from '../../format';
import { GLOSSARY } from '../../glossary';
import { useNow } from '../../useLiveState';
import type { ConnStatus, StateSnapshot } from '../../types';
import { Info } from './Info';
import { feedStatus, mmss, usd0 } from './simpleUtil';

export type ViewMode = 'simple' | 'advanced';

export function ViewToggle({ view, onChange }: { view: ViewMode; onChange: (v: ViewMode) => void }) {
  return (
    <div className="seg view-toggle" role="group" aria-label="View mode">
      <button className={view === 'simple' ? 'on' : ''} onClick={() => onChange('simple')}>Simple</button>
      <button className={view === 'advanced' ? 'on' : ''} onClick={() => onChange('advanced')}>Advanced</button>
    </div>
  );
}

export function SimpleHeader({ state, conn, view, onView, onSettings }: {
  state: StateSnapshot | null;
  conn: ConnStatus;
  view: ViewMode;
  onView: (v: ViewMode) => void;
  onSettings: () => void;
}) {
  const now = useNow(500);
  const price = state?.btc?.price ?? null;
  const m = state?.market ?? null;
  const strike = m?.strike ?? null;
  const dist = isNum(price) && isNum(strike) ? price - strike : null;
  const status = feedStatus(state, conn);

  const tau = m ? m.close_ts - now : null;
  const total = m ? m.close_ts - m.open_ts : 900;
  const progress = m && total > 0 ? clamp((now - m.open_ts) / total, 0, 1) : 0;
  const settling = isNum(tau) && tau <= 60 && tau > 0;

  let chip: { cls: string; text: string } | null = null;
  if (isNum(dist)) {
    const d = Math.round(Math.abs(dist));
    chip = d === 0 ? { cls: 'neutral', text: 'Right at strike' } : dist > 0 ? { cls: 'up', text: `${usd0(d)} above strike` } : { cls: 'down', text: `${usd0(d)} below strike` };
  }

  return (
    <header className="s-header">
      <div className="s-cell">
        <div className="s-label">BTC · Kalshi index <Info tip={GLOSSARY.btcPrice} align="left" /></div>
        <div className="s-big">{usd0(price)}</div>
      </div>

      <div className="s-cell">
        <div className="s-label">Strike <Info tip={GLOSSARY.strike} /></div>
        <div className="s-strike-row">
          <span className="s-mid">{usd0(strike)}</span>
          {chip && <span className={`chip ${chip.cls}`}>{chip.text}</span>}
        </div>
      </div>

      <div className="s-cell s-time">
        <div className="s-label">Time left <Info tip={GLOSSARY.countdown} /></div>
        {!m ? (
          <div className="s-mid">{DASH}</div>
        ) : !isNum(tau) || tau <= 0 ? (
          <div className="s-mid muted">Closed — next market soon</div>
        ) : settling ? (
          <div className="s-mid amber" title={GLOSSARY.settlement}>
            Settling{isNum(m.settlement_avg_so_far) ? ` — avg so far ${usd0(m.settlement_avg_so_far)}` : ''}
            <span className="s-sub"> · {mmss(tau)}</span>
          </div>
        ) : (
          <div className="s-mid">Closes in <span className={tau < 180 ? 'amber' : ''}>{mmss(tau)}</span></div>
        )}
        <div className="progress" aria-label="Time elapsed in this 15-minute market"><i style={{ width: `${progress * 100}%` }} /></div>
      </div>

      <div className="spacer" />

      <div className="s-right">
        {FIXTURE && <span className="badge fixture" title={GLOSSARY.fixture}>SAMPLE DATA</span>}
        {state?.mode === 'mock' && <span className="badge mock" title={GLOSSARY.mock}>MOCK DATA</span>}
        <span className={`pill ${status.kind}`} tabIndex={0} data-tip={status.details.join('\n')}>
          <span className="pdot" />{status.label}
        </span>
        <ViewToggle view={view} onChange={onView} />
        <button className="iconbtn" onClick={onSettings} title="Settings" aria-label="Settings">⚙</button>
      </div>
    </header>
  );
}
