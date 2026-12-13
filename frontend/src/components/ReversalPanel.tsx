import { DASH, fmtBtc, fmtNum, fmtTime, isNum, tfLabel, titleCase } from '../format';
import type { Analysis, ReversalScore, StateSnapshot, Zone } from '../types';
import { Bar, Empty, Gauge, KV, scoreColor } from './ui';

function Factors({ rs }: { rs: ReversalScore | null }) {
  if (!rs) return <Empty>No score</Empty>;
  return (
    <div>
      {rs.factors?.map((f) => (
        <div key={f.factor} title={f.reasons?.join('\n')} style={{ margin: '4px 0' }} className={f.enabled ? '' : 'faint'}>
          <div className={`bar-row ${f.enabled ? '' : 'disabled'}`} style={{ margin: 0 }}>
            <span>{titleCase(f.factor)}{!f.enabled && <span className="faint"> (off)</span>}</span>
            <Bar value={f.points} max={f.max_points || 1} color={f.enabled ? 'var(--green)' : 'var(--text-faint)'} />
            <span className="mono right">{fmtNum(f.points, 1)}/{fmtNum(f.max_points, 0)}</span>
          </div>
          {f.reasons?.length > 0 && <div className="small muted" style={{ paddingLeft: 118, opacity: f.enabled ? 1 : 0.5 }}>{f.reasons.join(' · ')}</div>}
        </div>
      ))}
      {rs.penalties?.map((p) => (
        <div key={p.name} className="bar-row" style={{ margin: '4px 0 0' }} title={p.reason}>
          <span className="neg">− {titleCase(p.name)}</span>
          <Bar value={p.points} max={30} color="var(--red)" />
          <span className="mono right neg">−{fmtNum(p.points, 1)}</span>
        </div>
      ))}
      {rs.penalties?.length > 0 && <div className="small neg" style={{ paddingLeft: 118 }}>{rs.penalties.map((p) => p.reason).join(' · ')}</div>}
      <div className="small muted" style={{ marginTop: 4 }}>Raw {fmtNum(rs.raw_score, 0)} → final {fmtNum(rs.score, 0)}</div>
    </div>
  );
}

function ScoreBlock({ rs, label, color }: { rs: ReversalScore | null; label: string; color: string }) {
  return (
    <div className="gauge">
      <Gauge value={rs?.score} label={label} color={scoreColor(rs?.score) === 'var(--text-dim)' ? color : scoreColor(rs?.score)} />
      <div className="cls" style={{ color: scoreColor(rs?.score) }}>{rs?.classification ?? DASH}</div>
      <div className="small muted" style={{ marginTop: 4, textAlign: 'left' }}>{rs?.thesis || ''}</div>
    </div>
  );
}

function ZoneLine({ label, z, price, strike }: { label: string; z: Zone | null; price: number | null; strike: number | null }) {
  if (!z) return <KV k={label} v={DASH} />;
  const mid = z.mid ?? (z.low + z.high) / 2;
  return (
    <KV
      k={label}
      v={
        <span>
          {fmtNum(z.low, 0)}–{fmtNum(z.high, 0)} <span className="faint">({tfLabel(z.timeframe)}, s{z.strength.toFixed(0)})</span>{' '}
          <span className="muted">{isNum(price) ? `${mid - price >= 0 ? '+' : ''}${(mid - price).toFixed(0)} to px` : ''}{isNum(strike) ? ` · ${mid - strike >= 0 ? '+' : ''}${(mid - strike).toFixed(0)} to K` : ''}</span>
        </span>
      }
    />
  );
}

function ObiMeter({ obi }: { obi: number | null | undefined }) {
  const v = isNum(obi) ? Math.max(-1, Math.min(1, obi)) : 0;
  return (
    <div style={{ position: 'relative', height: 12, background: 'var(--bg-3)', borderRadius: 3 }} title="Order book imbalance (bid−ask)/(bid+ask)">
      <div style={{ position: 'absolute', left: '50%', top: 0, bottom: 0, width: 1, background: 'var(--border-2)' }} />
      {isNum(obi) && (
        <div style={{ position: 'absolute', top: 1, bottom: 1, background: v >= 0 ? 'var(--green)' : 'var(--red)', left: v >= 0 ? '50%' : `${50 + v * 50}%`, width: `${Math.abs(v) * 50}%`, borderRadius: 2 }} />
      )}
    </div>
  );
}

function FlowBox({ a }: { a: Analysis | null }) {
  const o = a?.orderflow;
  if (!o) return <Empty>No order flow</Empty>;
  return (
    <>
      <div className="row" style={{ marginBottom: 4 }}>
        <span className="small muted" style={{ width: 28 }}>OBI</span>
        <div style={{ flex: 1 }}><ObiMeter obi={o.obi} /></div>
        <span className={`mono ${isNum(o.obi) ? (o.obi >= 0 ? 'pos' : 'neg') : ''}`} style={{ width: 52, textAlign: 'right' }}>{isNum(o.obi) ? (o.obi >= 0 ? '+' : '') + o.obi.toFixed(2) : DASH}</span>
      </div>
      <div className="kv">
        <KV k="CVD (window)" v={<span className={o.cvd >= 0 ? 'pos' : 'neg'}>{fmtNum(o.cvd, 2)} BTC</span>} />
        <KV k="CVD slope" v={<span className={o.cvd_slope >= 0 ? 'pos' : 'neg'}>{fmtNum(o.cvd_slope, 2)} BTC/min</span>} />
        <KV k="Aggr buy / sell vol" v={`${fmtNum(o.aggressive_buy_vol, 1)} / ${fmtNum(o.aggressive_sell_vol, 1)}`} />
        <KV k="Buy pressure" v={isNum(o.buy_pressure) ? `${(o.buy_pressure * 100).toFixed(0)}%` : DASH} />
        <KV k="Absorption" v={o.absorption ? <span className={o.absorption === 'bullish' ? 'pos' : 'neg'}>{o.absorption}</span> : <span className="faint">none</span>} />
        <KV k="CVD divergence" v={o.divergence ? <span className={o.divergence === 'bullish' ? 'pos' : 'neg'}>{o.divergence}</span> : <span className="faint">none</span>} />
      </div>
      <div className="sub-h">Volume confirmation</div>
      <div className="kv">
        <KV k="Relative volume" v={isNum(o.rel_volume) ? `${o.rel_volume.toFixed(2)}×` : DASH} />
        <KV k="Volume z-score" v={fmtNum(o.volume_z, 2)} />
        <KV k="Volume spike" v={o.volume_spike ? <span className="badge amber">SPIKE</span> : <span className="faint">no</span>} />
      </div>
      {o.notes?.length > 0 && <div className="small muted" style={{ marginTop: 4 }}>{o.notes.join(' · ')}</div>}
    </>
  );
}

export function ReversalPanel({ state }: { state: StateSnapshot | null }) {
  const a = state?.analysis ?? null;
  const price = state?.btc?.coinbase_price ?? state?.btc?.price ?? null; // zones are computed on Coinbase prices
  const strike = state?.btc?.strike_proxy ?? state?.market?.strike ?? null; // zones are in official BRTI prices (strike_proxy == strike)
  if (!a) return <Empty>Analysis not available yet (warming up or backend stale).</Empty>;
  const structKeys = Object.keys(a.structure ?? {}).sort((x, y) => Number(x) - Number(y));
  return (
    <div className="cols2">
      <div>
        <div className="gauges">
          <ScoreBlock rs={a.bullish} label="BULLISH → UP" color="var(--green)" />
          <ScoreBlock rs={a.bearish} label="BEARISH → DOWN" color="var(--red)" />
        </div>
        <div className="sub-h">Factor breakdown — bullish</div>
        <Factors rs={a.bullish} />
        <div className="sub-h">Factor breakdown — bearish</div>
        <Factors rs={a.bearish} />
      </div>

      <div>
        <div className="sub-h">Liquidity sweeps</div>
        {a.sweeps?.length ? (
          <table className="t">
            <thead><tr><th>Time</th><th>Dir</th><th>TF</th><th>Level</th><th>Status</th><th className="r">Q</th></tr></thead>
            <tbody>
              {a.sweeps.map((s, i) => (
                <tr key={i} title={Object.entries(s.components ?? {}).map(([k, v]) => `${k}: ${v.toFixed(2)}`).join('\n')}>
                  <td>{fmtTime(s.ts)}</td>
                  <td className={s.direction === 'bullish' ? 'pos' : 'neg'}>{s.direction === 'bullish' ? '▲ bull' : '▼ bear'}</td>
                  <td>{tfLabel(s.timeframe)}</td>
                  <td>{fmtBtc(s.level_price, 1)} <span className="faint">{s.level_kind}</span></td>
                  <td><span className={`badge ${s.status === 'confirmed' ? 'green' : s.status === 'failed' ? 'red' : 'amber'}`}>{s.status}</span></td>
                  <td className="r">{fmtNum(s.quality, 0)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        ) : <Empty>No recent sweeps</Empty>}

        <div className="sub-h">Nearest levels</div>
        <div className="kv" style={{ gridTemplateColumns: 'auto 1fr' }}>
          <ZoneLine label="Support (to price)" z={a.nearest_support} price={price} strike={strike} />
          <ZoneLine label="Resistance (to price)" z={a.nearest_resistance} price={price} strike={strike} />
          <ZoneLine label="Support (to strike)" z={a.nearest_support_to_strike} price={price} strike={strike} />
          <ZoneLine label="Resistance (to strike)" z={a.nearest_resistance_to_strike} price={price} strike={strike} />
        </div>

        <div className="sub-h">Active FVGs</div>
        {a.fvgs?.filter((f) => f.active && !f.invalidated).length ? (
          <table className="t">
            <thead><tr><th>Dir</th><th>TF</th><th>Range</th><th className="r">Fill</th><th className="r">Dist</th></tr></thead>
            <tbody>
              {a.fvgs.filter((f) => f.active && !f.invalidated).map((f) => (
                <tr key={f.id}>
                  <td className={f.direction === 'bullish' ? 'pos' : 'neg'}>{f.direction}</td>
                  <td>{tfLabel(f.timeframe)}</td>
                  <td>{fmtNum(f.bottom, 1)}–{fmtNum(f.top, 1)}</td>
                  <td className="r">{fmtNum(f.fill_pct, 0)}%</td>
                  <td className="r">{isNum(f.distance) ? (f.distance >= 0 ? '+' : '') + f.distance.toFixed(0) : DASH}</td>
                </tr>
              ))}
            </tbody>
          </table>
        ) : <Empty>No active FVGs</Empty>}
      </div>

      <div>
        <div className="sub-h">Order flow</div>
        <FlowBox a={a} />

        <div className="sub-h">Market structure</div>
        {structKeys.length ? (
          <table className="t">
            <thead><tr><th>TF</th><th>Trend</th><th>Last event</th></tr></thead>
            <tbody>
              {structKeys.map((k) => {
                const s = a.structure[k];
                const ev = s?.events?.[s.events.length - 1];
                return (
                  <tr key={k}>
                    <td>{tfLabel(Number(k))}</td>
                    <td className={s?.trend === 'bullish' ? 'pos' : s?.trend === 'bearish' ? 'neg' : 'muted'}>{s?.trend ?? DASH}</td>
                    <td>{ev ? `${ev.kind} ${ev.direction} @ ${fmtNum(ev.price, 0)} (${fmtTime(ev.ts)})` : DASH}</td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        ) : <Empty>No structure data</Empty>}

        <div className="sub-h">Current thesis</div>
        <div className="small">
          <div><span className="pos">Bullish:</span> {a.bullish?.thesis || DASH}</div>
          <div style={{ marginTop: 4 }}><span className="neg">Bearish:</span> {a.bearish?.thesis || DASH}</div>
        </div>
        {(a.targets_up?.length > 0 || a.targets_down?.length > 0) && (
          <>
            <div className="sub-h">Candidate BTC targets</div>
            <div className="small">
              <div><span className="pos">Up:</span> {a.targets_up?.slice(0, 4).map((t) => `${fmtNum(t.price, 0)} (${t.label || t.source})`).join(' · ') || DASH}</div>
              <div><span className="neg">Down:</span> {a.targets_down?.slice(0, 4).map((t) => `${fmtNum(t.price, 0)} (${t.label || t.source})`).join(' · ') || DASH}</div>
            </div>
          </>
        )}
      </div>
    </div>
  );
}
