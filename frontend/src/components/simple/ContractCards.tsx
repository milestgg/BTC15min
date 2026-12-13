import { DASH, clamp, isNum } from '../../format';
import { GLOSSARY } from '../../glossary';
import type { ContractEvaluation, Direction, StateSnapshot } from '../../types';
import { Info } from './Info';
import { cents, pct0 } from './simpleUtil';

function ScoreBar({ value, min }: { value: number | null | undefined; min: number }) {
  const v = isNum(value) ? clamp(value, 0, 100) : 0;
  const good = isNum(value) && value >= min;
  return (
    <div className="score">
      <div className="score-top">
        <span>Opportunity score <Info tip={GLOSSARY.score} /></span>
        <b className={good ? 'pos' : ''}>{isNum(value) ? Math.round(value) : DASH}</b>
      </div>
      <div className="score-bar" title={`Minimum needed: ${Math.round(min)}`}>
        <i className={good ? 'good' : ''} style={{ width: `${v}%` }} />
        <u style={{ left: `${clamp(min, 0, 100)}%` }} />
      </div>
      <div className="score-scale"><span>0</span><span style={{ left: `${clamp(min, 0, 100)}%` }}>needs {Math.round(min)}</span><span>100</span></div>
    </div>
  );
}

function Card({ dir, ev, min, active, qty }: { dir: Direction; ev: ContractEvaluation | null; min: number; active: boolean; qty: number | null }) {
  const up = dir === 'UP';
  if (isNum(ev?.quantity) && ev!.quantity! > 0) qty = ev!.quantity!;
  const ask = ev?.quote?.ask ?? null;
  const fair = ev?.fair_value ?? null;
  const diff = isNum(fair) && isNum(ask) ? fair - ask : null;
  let pill: { cls: string; text: string } | null = null;
  if (isNum(diff)) {
    const p = isNum(ev?.undervaluation_pct) ? ev!.undervaluation_pct! : isNum(ask) && ask > 0 ? diff / ask : null;
    const pc = isNum(p) ? ` (${pct0(Math.abs(p))})` : '';
    pill = Math.abs(diff) < 0.01 && (!isNum(p) || Math.abs(p) < 0.1)
      ? { cls: 'neutral', text: 'About fair' }
      : diff > 0 ? { cls: 'up', text: `Cheap by ${cents(diff)}${pc}` } : { cls: 'down', text: `Expensive by ${cents(Math.abs(diff))}${pc}` };
  }
  return (
    <div className={`ccard ${up ? 'up' : 'down'} ${active ? 'active' : ''}`}>
      <div className="cc-title">
        <span className={up ? 'pos' : 'neg'}>{up ? '▲ UP' : '▼ DOWN'}</span>
        <span className="cc-sub">{up ? 'finishes above strike' : 'finishes below strike'}</span>
        {active && <span className="cc-flag">Suggested</span>}
      </div>
      <div className="cc-nums">
        <div>
          <div className="cc-label">Buy price <Info tip={GLOSSARY.buyPrice} /></div>
          <div className="cc-big">{cents(ask)}</div>
        </div>
        <div>
          <div className="cc-label">Fair value <Info tip={GLOSSARY.fairValue} align="right" /></div>
          <div className="cc-mid">{cents(fair)}</div>
        </div>
      </div>
      {pill ? <span className={`chip ${pill.cls}`}>{pill.text}</span> : <span className="chip neutral">{DASH}</span>}
      <ScoreBar value={ev?.opportunity_score} min={min} />
      <details className="cc-details">
        <summary>Details</summary>
        <div className="kv">
          <span className="k">Sell price (bid)</span><span className="v">{cents(ev?.quote?.bid)}</span>
          <span className="k">Spread</span><span className="v">{cents(ev?.quote?.spread)}</span>
          <span className="k">Contracts available</span><span className="v">{isNum(ev?.quote?.ask_depth) ? Math.round(ev!.quote.ask_depth).toLocaleString('en-US') : DASH}</span>
          <span className="k">Est. fees per contract</span><span className="v">{cents(ev?.est_fees)}</span>
          <span className="k">Take profit at</span><span className="v">{cents(ev?.take_profit_bid ?? ev?.projected_exit_bid)}</span>
          <span className="k">Stop loss at</span><span className="v">{cents(ev?.stop_loss_bid)}</span>
          <span className="k">Net profit if it works</span>
          <span className="v">
            {cents(ev?.net_upside)}{isNum(ev?.net_upside_pct) ? ` (${pct0(ev!.net_upside_pct, true)})` : ''}{isNum(ev?.net_upside) && isNum(qty) ? ` (≈ $${(ev!.net_upside! * qty).toFixed(2)} for ${qty})` : ''}
          </span>
        </div>
      </details>
    </div>
  );
}

export function ContractCards({ state, minScore, qty }: { state: StateSnapshot | null; minScore: number; qty: number | null }) {
  const activeDir = state?.active_signals?.[0]?.direction ?? null;
  return (
    <div className="ccards">
      <Card dir="UP" ev={state?.contracts?.UP ?? null} min={minScore} active={activeDir === 'UP'} qty={qty} />
      <Card dir="DOWN" ev={state?.contracts?.DOWN ?? null} min={minScore} active={activeDir === 'DOWN'} qty={qty} />
    </div>
  );
}
