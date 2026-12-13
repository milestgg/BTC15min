import { DASH, fmtCents, fmtCentsSigned, fmtNum, fmtPct, fmtScore, fmtSignedUsd, isNum, titleCase } from '../format';
import type { ContractEvaluation, Direction, FairValue, StateSnapshot } from '../types';
import { Bar, Card, Empty, KV, scoreColor } from './ui';

function ContractCol({ dir, ev }: { dir: Direction; ev: ContractEvaluation | null }) {
  const up = dir === 'UP';
  if (!ev) {
    return (
      <div className={`contract ${up ? 'up' : 'down'}`}>
        <div className="c-title">{up ? '▲ UP (YES)' : '▼ DOWN (NO)'}</div>
        <Empty>No evaluation yet</Empty>
      </div>
    );
  }
  const q = ev.quote;
  const under = ev.undervaluation;
  return (
    <div className={`contract ${up ? 'up' : 'down'} ${ev.qualifies ? 'qual' : ''}`}>
      <div className="c-title">
        <span className={up ? 'pos' : 'neg'}>{up ? '▲ UP (YES)' : '▼ DOWN (NO)'}</span>
        {ev.setup_type !== 'none' ? <span className={`tag ${ev.setup_type}`}>{titleCase(ev.setup_type)}</span> : <span className="tag">no setup</span>}
        {ev.qualifies && <span className="badge green">qualifies</span>}
      </div>

      <div className="grp-h">Executable (bid / ask)</div>
      <div className="bidask">
        <div><div className="l">Bid</div><div className="n">{fmtCents(q?.bid)}</div></div>
        <div><div className="l">Ask</div><div className="n">{fmtCents(q?.ask)}</div></div>
        <div><div className="l">Spread</div><div className="n">{fmtCents(q?.spread)}</div></div>
      </div>
      <div className="kv">
        <KV k="Bid size / depth" v={`${fmtNum(q?.bid_size, 0)} / ${fmtNum(q?.bid_depth, 0)}`} />
        <KV k="Ask size / depth" v={`${fmtNum(q?.ask_size, 0)} / ${fmtNum(q?.ask_depth, 0)}`} />
      </div>

      <div className="grp-h">Model value (theoretical)</div>
      <div className="kv">
        <KV k="Fair value" v={<>{fmtCents(ev.fair_value)} <span className="faint">[{fmtCents(ev.fair_value_low)}–{fmtCents(ev.fair_value_high)}]</span></>} />
        <KV k="Undervaluation (FV − ask)" v={<span className={isNum(under) ? (under > 0 ? 'pos' : under < 0 ? 'neg' : '') : 'muted'}>{fmtCentsSigned(under)}</span>} />
      </div>

      <div className="grp-h">Scores</div>
      <div className="kv">
        <KV k="Reversal score" v={<span style={{ color: scoreColor(ev.reversal_score) }}>{fmtScore(ev.reversal_score)}</span>} />
        <KV k="Opportunity score" v={<span style={{ color: scoreColor(ev.opportunity_score) }}>{fmtNum(ev.opportunity_score, 1)}</span>} title="Heuristic 0–100, NOT a probability" />
      </div>
      <Bar value={ev.opportunity_score} color={scoreColor(ev.opportunity_score)} thick />

      <div className="grp-h">Trade economics (conditional on target)</div>
      <div className="kv">
        <KV k="BTC target" v={isNum(ev.btc_target) ? `${fmtNum(ev.btc_target, 0)} ${ev.target_source ? `(${ev.target_source})` : ''}` : DASH} />
        <KV k="BTC invalidation" v={fmtNum(ev.btc_invalidation, 0)} />
        <KV k="Projected exit bid" v={fmtCents(ev.projected_exit_bid)} />
        <KV k="Invalidation bid" v={fmtCents(ev.invalidation_bid)} />
        <KV k="Est. round-trip fees" v={fmtCents(ev.est_fees)} />
        <KV k="Net profit (if target)" v={<span className={isNum(ev.net_upside) ? (ev.net_upside > 0 ? 'pos' : 'neg') : 'muted'}>{fmtCentsSigned(ev.net_upside)}</span>} />
        <KV k="Downside" v={fmtCents(ev.downside)} />
        <KV k="R:R" v={isNum(ev.risk_reward) ? ev.risk_reward.toFixed(2) : DASH} />
      </div>

      {ev.failed_gates?.length > 0 && (
        <details>
          <summary>Failed gates ({ev.failed_gates.length})</summary>
          <ul className="bul small neg">{ev.failed_gates.map((g, i) => <li key={i}>{g}</li>)}</ul>
        </details>
      )}
      {ev.explanation?.length > 0 && (
        <details open={ev.qualifies}>
          <summary>Explanation</summary>
          <ul className="bul small">{ev.explanation.map((g, i) => <li key={i}>{g}</li>)}</ul>
        </details>
      )}
    </div>
  );
}

function FairValueBox({ fv }: { fv: FairValue | null }) {
  if (!fv) return <Empty>Fair value not available yet</Empty>;
  return (
    <div className="kv" style={{ gridTemplateColumns: 'auto 1fr auto 1fr', gap: '2px 14px' }}>
      <KV k="P(UP)" v={<>{fmtPct(fv.p_up, 1)} <span className="faint">[{fmtPct(fv.p_up_low, 0)}–{fmtPct(fv.p_up_high, 0)}]</span></>} />
      <KV k="Δ per +$100" v={<span className={fv.delta_up_per_100 >= 0 ? 'pos' : 'neg'}>{fmtCentsSigned(fv.delta_up_per_100)}</span>} title="Change in P(UP) per +$100 BTC" />
      <KV k="Θ per minute" v={<span className="neg">{fmtCentsSigned(fv.theta_up_per_min)}</span>} title="Change in P(UP) per minute elapsed, price unchanged" />
      <KV k="Settle mean ± sd" v={`${fmtNum(fv.mean_settlement, 1)} ± ${fmtNum(fv.sd_settlement, 1)}`} />
      <KV k="σ per √s" v={isNum(fv.sigma_per_sec) ? `${(fv.sigma_per_sec * 1e4).toFixed(2)} bps` : DASH} />
      <KV
        k="60s averaging window"
        v={fv.in_averaging_window ? <span className="badge amber">IN WINDOW · {fv.observed_samples}/60 obs</span> : <span className="muted">not yet ({fv.observed_samples} obs)</span>}
      />
    </div>
  );
}

export function ContractPanel({ state }: { state: StateSnapshot | null }) {
  const fv = state?.fair_value ?? null;
  return (
    <Card title="Kalshi contracts" right={<span className="note">Model value ≠ executable price</span>}>
      <div className="contracts">
        <ContractCol dir="UP" ev={state?.contracts?.UP ?? null} />
        <ContractCol dir="DOWN" ev={state?.contracts?.DOWN ?? null} />
      </div>
      <div className="sub-h" style={{ marginTop: 12 }}>Fair value details (theoretical, no indicator adjustments)</div>
      <FairValueBox fv={fv} />
      <p className="note" style={{ margin: '6px 0 0' }}>
        Entries execute at the ask, exits at the bid. Fair value is a settlement-distribution estimate vs. the BRTI-based strike; net profit is conditional on BTC reaching the target, not a forecast.
        
        {fv && isNum(fv.ref_price) && <> Ref {fmtNum(fv.ref_price, 2)} vs strike {fmtNum(fv.strike, 2)} ({fmtSignedUsd(fv.ref_price - fv.strike)}).</>}
      </p>
    </Card>
  );
}
