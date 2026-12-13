import { useEffect, useMemo, useState } from 'react';
import { api, unwrapList } from '../api';
import { DASH, fmtCents, fmtDateTime, fmtDur, fmtUsd, isNum, pnlClass, titleCase } from '../format';
import { policyLabel, plainExitReason } from '../plainEnglish';
import type { PaperTrade, PolicyCompareRow, StateSnapshot } from '../types';
import { Empty } from './ui';

function fmtMetric(key: string, v: unknown): string {
  if (v === null || v === undefined) return DASH;
  if (typeof v === 'boolean') return v ? 'yes' : 'no';
  if (typeof v === 'string') return v;
  if (!isNum(v)) return DASH;
  const k = key.toLowerCase();
  if (/(rate|pct|percent)/.test(k)) return Math.abs(v) <= 1 ? `${(v * 100).toFixed(1)}%` : `${v.toFixed(1)}%`;
  if (/(mfe|mae)/.test(k)) return fmtCents(v);
  if (/hold|duration/.test(k)) return fmtDur(v);
  if (/factor|ratio|expectancy_r/.test(k)) return Number.isFinite(v) ? v.toFixed(2) : '∞';
  if (/(pnl|profit|drawdown|avg_win|avg_loss|fees|expectancy|(^|_)win$|(^|_)loss$)/.test(k)) return fmtUsd(v);
  return Number.isInteger(v) ? String(v) : v.toFixed(2);
}

function metricClass(key: string, v: unknown): string {
  return isNum(v) && /(pnl|profit$|net)/i.test(key) ? pnlClass(v) : '';
}

function SubTable({ name, obj }: { name: string; obj: Record<string, unknown> }) {
  const rowKeys = Object.keys(obj);
  if (!rowKeys.length) return null;
  const isNested = rowKeys.every((k) => obj[k] && typeof obj[k] === 'object' && !Array.isArray(obj[k]));
  const cols = isNested ? [...new Set(rowKeys.flatMap((k) => Object.keys(obj[k] as object)))] : ['value'];
  return (
    <div className="scroll-x">
      <div className="sub-h">{titleCase(name)}</div>
      <table className="t">
        <thead><tr><th>{titleCase(name.replace(/^by_/, ''))}</th>{cols.map((c) => <th key={c} className="r">{titleCase(c)}</th>)}</tr></thead>
        <tbody>
          {rowKeys.map((rk) => (
            <tr key={rk}>
              <td>{rk}</td>
              {cols.map((c) => {
                const val = isNested ? (obj[rk] as Record<string, unknown>)[c] : obj[rk];
                return <td key={c} className={`r ${metricClass(c, val)}`}>{fmtMetric(c, val)}</td>;
              })}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

export function PaperPanel({ state, tradeEvents }: { state: StateSnapshot | null; tradeEvents: Record<string, PaperTrade> }) {
  const [metrics, setMetrics] = useState<Record<string, unknown> | null>(null);
  const [trades, setTrades] = useState<PaperTrade[]>([]);
  const [compare, setCompare] = useState<PolicyCompareRow[]>([]);
  const [policyFilter, setPolicyFilter] = useState<string>('all');
  const [err, setErr] = useState<string | null>(null);

  useEffect(() => {
    let off = false;
    const load = async () => {
      try {
        const [m, t, c] = await Promise.all([api.paperMetrics(), api.paperTrades(), api.paperCompare().catch(() => [] as PolicyCompareRow[])]);
        if (off) return;
        setMetrics(m);
        setCompare(c);
        setTrades(unwrapList<PaperTrade>(t, 'trades'));
        setErr(null);
      } catch (e) {
        if (!off) setErr(e instanceof Error ? e.message : String(e));
      }
    };
    void load();
    const id = window.setInterval(() => void load(), 10000);
    return () => {
      off = true;
      window.clearInterval(id);
    };
  }, []);

  const m = (metrics && Object.keys(metrics).length ? metrics : state?.paper?.metrics) ?? null;
  const scalars = m ? Object.entries(m).filter(([, v]) => v === null || typeof v !== 'object') : [];
  const objects = m ? Object.entries(m).filter(([k, v]) => k !== 'by_policy' && v && typeof v === 'object' && !Array.isArray(v)) : [];

  const open = state?.paper?.open_trades ?? [];
  const all = useMemo(() => {
    const map = new Map<string, PaperTrade>();
    for (const t of trades) map.set(t.id, t);
    for (const t of Object.values(tradeEvents)) map.set(t.id, t);
    for (const t of open) map.set(t.id, t);
    return [...map.values()].sort((a, b) => (b.entry_ts ?? 0) - (a.entry_ts ?? 0));
  }, [trades, tradeEvents, open]);

  const policies = useMemo(() => [...new Set(all.map((t) => t.policy ?? 'default'))], [all]);

  return (
    <div>
      {err && <div className="err">Could not load paper-trading data: {err}</div>}
      <div className="note" style={{ marginBottom: 6 }}>Paper trading only — simulated fills walk the Kalshi book with delay and fees. Results are not live performance.</div>
      {scalars.length ? (
        <div className="metrics">
          {scalars.map(([k, v]) => (
            <div key={k} className="metric">
              <div className="l">{titleCase(k.replace(/_s$/, ''))}</div>
              <div className={`n ${metricClass(k, v)}`}>{fmtMetric(k, v)}</div>
            </div>
          ))}
        </div>
      ) : <Empty>No metrics yet</Empty>}
      <div className="cols2" style={{ marginTop: 8 }}>
        {objects.map(([k, v]) => <SubTable key={k} name={k} obj={v as Record<string, unknown>} />)}
      </div>

      <CompareTable rows={compare} />

      <div className="sub-h" style={{ marginTop: 12 }}>Open trades ({open.length})</div>
      <TradeTable rows={open} emptyMsg="No open paper trades" />
      <div className="sub-h" style={{ marginTop: 12 }}>
        All trades{' '}
        <select value={policyFilter} onChange={(e) => setPolicyFilter(e.target.value)} aria-label="Filter by exit rule">
          <option value="all">All exit rules</option>
          {policies.map((p) => <option key={p} value={p}>{policyLabel(p)}</option>)}
        </select>
      </div>
      <TradeTable rows={policyFilter === 'all' ? all : all.filter((t) => (t.policy ?? 'default') === policyFilter)} emptyMsg="No paper trades yet" scroll />
    </div>
  );
}

function TradeTable({ rows, emptyMsg, scroll }: { rows: PaperTrade[]; emptyMsg: string; scroll?: boolean }) {
  if (!rows.length) return <Empty>{emptyMsg}</Empty>;
  return (
    <div className={scroll ? 'scroll' : 'scroll-x'}>
      <table className="t">
        <thead>
          <tr><th>Entry</th><th>Exit rule</th><th>Dir</th><th>Setup</th><th>Status</th><th className="r">Qty</th><th className="r" title="Entry cost incl. fee">Stake</th><th className="r">Entry px</th><th className="r">Exit px</th><th className="r">P&amp;L</th><th>Exit reason</th><th className="r">MFE</th><th className="r">MAE</th><th className="r">Hold</th><th>Note</th></tr>
        </thead>
        <tbody>
          {rows.map((t) => (
            <tr key={t.id}>
              <td>{fmtDateTime(t.entry_ts)}</td>
              <td className="txt" title={t.policy}>{policyLabel(t.policy)}</td>
              <td className={t.direction === 'UP' ? 'pos' : 'neg'}>{t.direction}</td>
              <td className="txt">{titleCase(t.setup_type)}</td>
              <td className="txt"><span className={`badge ${t.status === 'open' ? 'blue' : t.status === 'closed' ? '' : 'amber'}`}>{t.status}</span>
                {t.status === 'open' && t.trailing ? <span className="badge green" style={{ marginLeft: 4 }} title="Trailing take-profit: no fixed sell price. It sells when the bid pulls back from its peak.">{`Trailing · peak ${isNum(t.peak_bid) ? Math.round(t.peak_bid * 100) : '—'}¢ · sells below ${isNum(t.trail_bid) ? Math.round(t.trail_bid * 100) : '—'}¢`}</span> : null}
                {t.status === 'open' && (t.working_latched_ts || t.working) ? <span className="badge green" style={{ marginLeft: 4 }} title={t.breakeven_stop_bid ? `Sells flat if the bid falls to ${(t.breakeven_stop_bid * 100).toFixed(1)}c` : 'In profit at the current bid: the fading-setup exits are paused'}>{t.working_latched_ts ? `Working · stop at breakeven${t.breakeven_stop_bid ? ` ${(t.breakeven_stop_bid * 100).toFixed(1)}c` : ''}` : 'Working'}</span> : null}</td>
              <td className="r">{t.qty}</td>
              <td className="r">{isNum(t.entry_price) ? `$${(t.entry_price * t.qty + (t.entry_fee ?? 0)).toFixed(2)}` : DASH}</td>
              <td className="r">{fmtCents(t.entry_price)}</td>
              <td className="r">{fmtCents(t.exit_price)}</td>
              <td className={`r ${pnlClass(t.pnl)}`}>{fmtUsd(t.pnl)}</td>
              <td className="txt" title={t.exit_reason ?? ''}>{t.exit_reason ? plainExitReason(t.exit_reason, null, null, null, isNum(t.pnl) ? t.pnl > 0 : null) : DASH}</td>
              <td className="r">{fmtCents(t.mfe)}</td>
              <td className="r">{fmtCents(t.mae)}</td>
              <td className="r">{fmtDur(t.hold_s)}</td>
              <td className="txt faint">{t.note}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

const pc = (v: number | null | undefined) => (isNum(v) ? `${(v * 100).toFixed(0)}%` : DASH);

function CompareTable({ rows }: { rows: PolicyCompareRow[] }) {
  if (!rows.length) return null;
  const best = Math.max(...rows.map((r) => r.net_pnl));
  const hasTrades = rows.some((r) => r.trades > 0);
  return (
    <div style={{ marginTop: 12 }}>
      <div className="sub-h">Exit rule comparison</div>
      <div className="note" style={{ marginBottom: 4 }}>Same signals and prices for all rules; protective exits shared.</div>
      <div className="scroll-x">
        <table className="t">
          <thead>
            <tr>
              <th>Exit rule</th><th className="r">Trades</th><th className="r">Wins</th><th className="r">Losses</th><th className="r">Win rate</th>
              <th className="r">Net P&amp;L</th><th className="r">Avg P&amp;L</th><th className="r" title="Average entry cost incl. fee">Avg stake</th><th className="r" title="Net P&amp;L / total entry cost">Return on stake</th><th className="r">Profit factor</th><th className="r">Max drawdown</th>
              <th className="r">Worst trade</th><th className="r">Stopped out</th><th className="r" title="Trades held to settlement: count (wins/losses) and net P&amp;L">Held to settle</th>
              <th className="r">Avg hold</th><th className="r">Avg peak gain</th>
              <th className="r">Peak ≥ +40%</th><th className="r">≥ +60%</th><th className="r">≥ +80%</th><th className="r">≥ +100%</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((r) => (
              <tr key={r.policy} className={hasTrades && r.net_pnl === best ? 'best-row' : ''} style={hasTrades && r.net_pnl === best ? { background: 'rgba(52,199,89,0.12)' } : undefined}>
                <td className="txt" title={r.policy}>{policyLabel(r.policy)}</td>
                <td className="r">{r.trades}</td>
                <td className="r">{r.wins}</td>
                <td className="r">{r.losses}</td>
                <td className="r">{pc(r.win_rate)}</td>
                <td className={`r ${pnlClass(r.net_pnl)}`}>{fmtUsd(r.net_pnl)}</td>
                <td className={`r ${pnlClass(r.avg_pnl)}`}>{fmtUsd(r.avg_pnl)}</td>
                <td className="r">{isNum(r.avg_stake) ? `$${r.avg_stake.toFixed(2)}` : DASH}</td>
                <td className={`r ${pnlClass(r.return_on_stake)}`}>{pc(r.return_on_stake)}</td>
                <td className="r">{isNum(r.profit_factor) ? r.profit_factor.toFixed(2) : DASH}</td>
                <td className="r">{fmtUsd(r.max_drawdown)}</td>
                <td className={`r ${isNum(r.max_loss_pct) && r.max_loss_pct > 0 ? 'neg' : ''}`}>{isNum(r.max_loss_pct) ? (r.max_loss_pct > 0 ? `−${(r.max_loss_pct * 100).toFixed(0)}%` : '0%') : DASH}</td>
                <td className="r">{isNum(r.stopped_out) ? r.stopped_out : DASH}</td>
                <td className="r" title={isNum(r.held_net_pnl) ? `Held-to-settle net ${fmtUsd(r.held_net_pnl)}` : undefined}>{isNum(r.held_count) ? `${r.held_count} (${r.held_wins ?? 0}W/${r.held_losses ?? 0}L)` : DASH}</td>
                <td className="r">{fmtDur(r.avg_hold_s)}</td>
                <td className="r">{pc(r.avg_peak_gain_pct)}</td>
                <td className="r">{pc(r.peak_ge_40)}</td>
                <td className="r">{pc(r.peak_ge_60)}</td>
                <td className="r">{pc(r.peak_ge_80)}</td>
                <td className="r">{pc(r.peak_ge_100)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
}
