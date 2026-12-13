import { useEffect, useState } from 'react';
import { api } from '../api';
import { DASH, fmtBtc, fmtCents, fmtNum, isNum, titleCase } from '../format';
import type { Direction, Projection, ScenarioGrid, ScenarioResult, StateSnapshot } from '../types';
import { Empty } from './ui';

function nearestIdx(arr: number[], v: number | null | undefined): number {
  if (!isNum(v) || !arr.length) return -1;
  let best = 0;
  for (let i = 1; i < arr.length; i++) if (Math.abs(arr[i] - v) < Math.abs(arr[best] - v)) best = i;
  return best;
}

function Heat({ title, grid, values, color, curIdx, strikeIdx, strike, rawStrike }: {
  title: string; grid: ScenarioGrid; values: number[][]; color: string; curIdx: number; strikeIdx: number; strike: number | null; rawStrike: number | null;
}) {
  return (
    <div className="scroll-x">
      <div className="sub-h">{title}</div>
      <table className="t heat">
        <thead>
          <tr><th>BRTI \ +s</th>{grid.horizons.map((h) => <th key={h} className="r">+{h}s</th>)}</tr>
        </thead>
        <tbody>
          {grid.prices.map((p, i) => (
            <tr key={i} className={`${i === curIdx ? 'cur' : ''} ${i === strikeIdx ? 'strike' : ''}`}>
              <td title={i === strikeIdx && isNum(strike) ? `row nearest the official strike (${strike.toFixed(2)}); floor_strike ${isNum(rawStrike) ? rawStrike.toFixed(2) : DASH}` : undefined}>
                {fmtBtc(p, 0)}
                {i === curIdx && <span className="amber"> ◂ now (BRTI)</span>}
                {i === strikeIdx && <span style={{ color: 'var(--blue)' }}> K</span>}
              </td>
              {grid.horizons.map((_, j) => {
                const v = values[i]?.[j];
                return (
                  <td key={j} className="cell" style={{ background: isNum(v) ? `color-mix(in srgb, ${color} ${Math.round(v * 70)}%, transparent)` : undefined }}>
                    {isNum(v) ? fmtCents(v) : DASH}
                  </td>
                );
              })}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function Calculator({ state }: { state: StateSnapshot | null }) {
  // the calculator works in official BRTI prices, exactly like the backend
  const ref = state?.btc?.price ?? null;
  const [price, setPrice] = useState<string>('');
  const [horizon, setHorizon] = useState<string>('30');
  const [res, setRes] = useState<ScenarioResult | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    if (price === '' && isNum(ref)) setPrice(ref.toFixed(0));
  }, [ref, price]);

  const run = async () => {
    const p = Number(price);
    const h = Number(horizon);
    if (!Number.isFinite(p) || !Number.isFinite(h) || h < 0) {
      setErr('Enter a numeric BRTI price and a non-negative horizon (seconds).');
      return;
    }
    setBusy(true);
    setErr(null);
    try {
      setRes(await api.scenario(p, h));
    } catch (e) {
      setErr(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  };

  return (
    <div>
      <div className="sub-h">Scenario calculator</div>
      <div className="row wrap">
        <label className="small muted">BRTI price
          <input type="number" step="1" value={price} onChange={(e) => setPrice(e.target.value)} style={{ width: 110, display: 'block' }} />
        </label>
        <label className="small muted">Horizon (s)
          <input type="number" step="5" min="0" value={horizon} onChange={(e) => setHorizon(e.target.value)} style={{ width: 80, display: 'block' }} />
        </label>
        <button className="btn primary" style={{ alignSelf: 'flex-end' }} disabled={busy} onClick={() => void run()}>{busy ? '…' : 'Calculate'}</button>
      </div>
      {err && <div className="err">{err}</div>}
      {res && (
        <div className="kv" style={{ marginTop: 8, maxWidth: 360 }}>
          <span className="k">UP theoretical</span>
          <span className="v pos">{fmtCents(res.up_value)} <span className="faint">[{fmtCents(res.up_low)}–{fmtCents(res.up_high)}]</span></span>
          <span className="k">DOWN theoretical</span>
          <span className="v neg">{fmtCents(isNum(res.down_value) ? res.down_value : null)} <span className="faint">[{fmtCents(isNum(res.up_high) ? 1 - res.up_high : null)}–{fmtCents(isNum(res.up_low) ? 1 - res.up_low : null)}]</span></span>
          <span className="k">Settlement mean ± sd</span><span className="v">{fmtNum(res.mean, 1)} ± {fmtNum(res.sd, 1)}</span>
          <span className="k">τ after horizon</span><span className="v">{fmtNum(res.tau_after_s, 0)} s</span>
        </div>
      )}
      <p className="note">Theoretical model values for an assumed price after the horizon — not executable prices, not a forecast.</p>
    </div>
  );
}

function ProjTable({ dir, p }: { dir: Direction; p: Projection | null }) {
  const up = dir === 'UP';
  if (!p) return <Empty>No {dir} projection</Empty>;
  return (
    <div className="scroll-x">
      <div className="sub-h">
        <span className={up ? 'pos' : 'neg'}>{dir}</span> — target {fmtBtc(p.btc_target, 0)} ({p.target_source ? titleCase(p.target_source) : DASH}) · invalidation {fmtBtc(p.btc_invalidation, 0)}
        {isNum(p.invalidation_bid) && <> · inv. bid {fmtCents(p.invalidation_bid)}</>}
      </div>
      {p.points?.length ? (
        <table className="t">
          <thead><tr><th className="r">Horizon</th><th className="r">BTC</th><th className="r">τ left</th><th className="r">Fair UP</th><th className="r">Fair DOWN</th><th className="r">Exit bid {dir}</th></tr></thead>
          <tbody>
            {p.points.map((pt, i) => (
              <tr key={i}>
                <td className="r">+{pt.horizon_s}s</td>
                <td className="r">{fmtBtc(pt.btc_price, 0)}</td>
                <td className="r">{fmtNum(pt.tau_s, 0)}s</td>
                <td className="r">{fmtCents(pt.fair_value_up)}</td>
                <td className="r">{fmtCents(pt.fair_value_down)}</td>
                <td className="r"><b>{fmtCents(up ? pt.exit_bid_up : pt.exit_bid_down)}</b></td>
              </tr>
            ))}
          </tbody>
        </table>
      ) : <Empty>No points</Empty>}
    </div>
  );
}

export function ScenarioPanel({ state }: { state: StateSnapshot | null }) {
  const g = state?.scenario_grid ?? null;
  const cur = state?.btc?.price ?? null; // grid rows are in BRTI terms
  const strike = state?.market?.strike ?? null;
  const rawStrike = state?.market?.strike ?? null;
  return (
    <div>
      <div className="cols2">
        {g && g.prices?.length ? (
          <>
            <Heat title="UP (YES) theoretical value" grid={g} values={g.up} color="var(--green)" curIdx={nearestIdx(g.prices, cur)} strikeIdx={nearestIdx(g.prices, strike)} strike={strike} rawStrike={rawStrike} />
            <Heat title="DOWN (NO) theoretical value" grid={g} values={g.down} color="var(--red)" curIdx={nearestIdx(g.prices, cur)} strikeIdx={nearestIdx(g.prices, strike)} strike={strike} rawStrike={rawStrike} />
          </>
        ) : <Empty>Scenario grid not available yet</Empty>}
        <Calculator state={state} />
      </div>
      <div className="sub-h" style={{ marginTop: 14 }}>Projection — conditional scenarios, not forecasts</div>
      <div className="cols2">
        <ProjTable dir="UP" p={state?.projections?.UP ?? null} />
        <ProjTable dir="DOWN" p={state?.projections?.DOWN ?? null} />
      </div>
      <p className="note">Exit bids are conservative executable estimates (theoretical − half-spread − slippage). The grid shows model value if BTC were at the row price after the column horizon, rest of path linear.</p>
    </div>
  );
}
