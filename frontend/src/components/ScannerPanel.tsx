import { useEffect, useMemo, useState } from 'react';
import { api, unwrapList } from '../api';
import { DASH, fmtBtc, fmtCents, fmtCentsSigned, fmtDateTime, fmtDur, fmtMmss, fmtNum, fmtTime, isNum, titleCase } from '../format';
import { notifyPermission, requestNotifyPermission } from '../alerts';
import { useNow } from '../useLiveState';
import type { ExitAlert, Signal, StateSnapshot } from '../types';
import { Card, Empty, scoreColor } from './ui';

export interface AlertPrefs {
  desktop: boolean;
  audio: boolean;
}

function SignalCard({ s, state }: { s: Signal; state: StateSnapshot | null }) {
  const now = useNow(500);
  const age = now - s.ts;
  const close = state?.market && state.market.ticker === s.ticker ? state.market.close_ts : null;
  const remaining = close !== null ? close - now : s.tau_s - age;
  const holdLeft = s.max_hold_s - age;
  const up = s.direction === 'UP';
  return (
    <div className={`signal ${up ? '' : 'down'}`}>
      <div className="signal-h">
        <span className={`dir ${up ? 'pos' : 'neg'}`}>{up ? '▲ BUY UP (YES)' : '▼ BUY DOWN (NO)'}</span>
        <span className={`tag ${s.setup_type}`}>{titleCase(s.setup_type)}</span>
        <span className="spacer" />
        <span title="Opportunity score (heuristic, not a probability)" className="mono" style={{ fontSize: 18, fontWeight: 700, color: scoreColor(s.opportunity_score) }}>{fmtNum(s.opportunity_score, 1)}</span>
      </div>
      <div className="grid">
        <div><div className="k">Entry (ask)</div><div className="v">{fmtCents(s.entry_ask)}</div></div>
        <div><div className="k">Target exit bid</div><div className="v pos">{fmtCents(s.projected_exit_bid)}</div></div>
        <div><div className="k">Invalidation bid</div><div className="v neg">{fmtCents(s.invalidation_bid)}</div></div>
        <div><div className="k">BTC target</div><div className="v">{fmtBtc(s.btc_target_brti ?? s.btc_target, 0)}</div></div>
        <div><div className="k">BTC invalidation</div><div className="v">{fmtBtc(s.btc_invalidation_brti ?? s.btc_invalidation, 0)}</div></div>
        <div><div className="k">Est. net upside</div><div className={`v ${isNum(s.net_profit_est) && s.net_profit_est > 0 ? 'pos' : 'neg'}`}>{fmtCentsSigned(s.net_profit_est)} <span className="faint">R:R {isNum(s.risk_reward) ? s.risk_reward.toFixed(1) : DASH}</span></div></div>
        <div><div className="k">Signal age</div><div className="v">{fmtDur(age)}</div></div>
        <div><div className="k">Time to close</div><div className={`v ${remaining < 120 ? 'amber' : ''}`}>{fmtMmss(remaining)}</div></div>
        <div><div className="k">Max hold left</div><div className={`v ${holdLeft <= 0 ? 'neg' : ''}`}>{holdLeft > 0 ? fmtDur(holdLeft) : 'expired'}</div></div>
      </div>
      <div className="small muted">Reversal {fmtNum(s.reversal_score, 0)} · FV {fmtCents(s.fair_value)} · undervalued {fmtCentsSigned(s.undervaluation)} · BRTI at signal {fmtBtc(s.btc_price_brti ?? s.btc_price, 0)}</div>
      {s.explanation?.length > 0 && <ul className="bul small">{s.explanation.map((e, i) => <li key={i}>{e}</li>)}</ul>}
      <div className="note">Estimates are conditional on the BTC target being reached within max hold; entry/exit are executable ask/bid, fees included.</div>
    </div>
  );
}

export function ScannerPanel({ state, exitEvents, alertPrefs, setAlertPrefs }: {
  state: StateSnapshot | null;
  exitEvents: ExitAlert[];
  alertPrefs: AlertPrefs;
  setAlertPrefs: (p: AlertPrefs) => void;
}) {
  const [perm, setPerm] = useState(notifyPermission());
  const active = state?.active_signals ?? [];
  const exits = useMemo(() => {
    const seen = new Set<string>();
    const all = [...exitEvents, ...(state?.recent_exit_alerts ?? [])].filter((a) => {
      const k = `${a.signal_id}|${a.reason}|${Math.round(a.ts)}`;
      if (seen.has(k)) return false;
      seen.add(k);
      return true;
    });
    return all.sort((a, b) => b.ts - a.ts).slice(0, 30);
  }, [exitEvents, state?.recent_exit_alerts]);

  const toggleDesktop = async () => {
    if (!alertPrefs.desktop) {
      const p = await requestNotifyPermission();
      setPerm(p);
    }
    setAlertPrefs({ ...alertPrefs, desktop: !alertPrefs.desktop });
  };

  return (
    <Card
      title="Opportunity scanner"
      right={
        <span className="row" style={{ textTransform: 'none', letterSpacing: 0 }}>
          <label className="checkbox small" title={perm === 'denied' ? 'Notifications blocked in browser settings' : 'Desktop notification on new signal / exit alert'}>
            <input type="checkbox" checked={alertPrefs.desktop} onChange={() => void toggleDesktop()} /> Desktop{perm === 'denied' ? ' (blocked)' : ''}
          </label>
          <label className="checkbox small">
            <input type="checkbox" checked={alertPrefs.audio} onChange={() => setAlertPrefs({ ...alertPrefs, audio: !alertPrefs.audio })} /> Audio
          </label>
        </span>
      }
    >
      {active.length > 0 ? (
        active.map((s) => <SignalCard key={s.id} s={s} state={state} />)
      ) : (
        <div className="notrade">
          <div className="big">NO TRADE</div>
          <div className="small muted" style={{ marginBottom: 4 }}>No opportunity currently qualifies.</div>
          {state?.no_trade?.reasons?.length ? (
            <ul className="bul small">{state.no_trade.reasons.map((r, i) => <li key={i}>{r}</li>)}</ul>
          ) : (
            <Empty>{state ? 'No reasons reported.' : 'Waiting for backend…'}</Empty>
          )}
        </div>
      )}

      <div className="sub-h">Exit alerts</div>
      {exits.length ? (
        <div style={{ maxHeight: 160, overflow: 'auto' }}>
          {exits.map((a, i) => (
            <div key={i} className="alert-item small">
              <span className="mono faint">{fmtTime(a.ts)}</span>
              <span className="badge amber">{a.reason}</span>
              <span style={{ flex: 1 }}>{a.detail}</span>
              <span className="mono">{fmtCents(a.bid)}</span>
            </div>
          ))}
        </div>
      ) : <Empty>No exit alerts</Empty>}
    </Card>
  );
}

export function SignalHistory({ state, signalEvents }: { state: StateSnapshot | null; signalEvents: Signal[] }) {
  const [rows, setRows] = useState<Signal[]>([]);
  const [err, setErr] = useState<string | null>(null);
  useEffect(() => {
    let off = false;
    const load = () =>
      api.signals(200).then((r) => {
        if (!off) {
          setRows(unwrapList<Signal>(r, 'signals'));
          setErr(null);
        }
      }).catch((e: unknown) => {
        if (!off) setErr(e instanceof Error ? e.message : String(e));
      });
    void load();
    const id = window.setInterval(() => void load(), 10000);
    return () => {
      off = true;
      window.clearInterval(id);
    };
  }, []);
  const merged = useMemo(() => {
    const m = new Map<string, Signal>();
    for (const s of rows) m.set(s.id, s);
    for (const s of signalEvents) m.set(s.id, s);
    for (const s of state?.active_signals ?? []) m.set(s.id, s);
    return [...m.values()].sort((a, b) => b.ts - a.ts);
  }, [rows, signalEvents, state?.active_signals]);

  return (
    <div>
      {err && <div className="err">Could not load signal history: {err}</div>}
      {merged.length === 0 ? <Empty>No signals yet</Empty> : (
        <div className="scroll">
          <table className="t">
            <thead>
              <tr><th>Time</th><th>Dir</th><th>Setup</th><th className="r">Entry</th><th className="r">Target bid</th><th className="r">Opp</th><th className="r">Rev</th><th className="r">Net est.</th><th className="r">R:R</th><th>Status</th><th>Exit reason</th><th>Exit</th></tr>
            </thead>
            <tbody>
              {merged.map((s) => (
                <tr key={s.id}>
                  <td>{fmtDateTime(s.ts)}</td>
                  <td className={s.direction === 'UP' ? 'pos' : 'neg'}>{s.direction}</td>
                  <td className="txt">{titleCase(s.setup_type)}</td>
                  <td className="r">{fmtCents(s.entry_ask)}</td>
                  <td className="r">{fmtCents(s.projected_exit_bid)}</td>
                  <td className="r" style={{ color: scoreColor(s.opportunity_score) }}>{fmtNum(s.opportunity_score, 1)}</td>
                  <td className="r">{fmtNum(s.reversal_score, 0)}</td>
                  <td className="r">{fmtCentsSigned(s.net_profit_est)}</td>
                  <td className="r">{isNum(s.risk_reward) ? s.risk_reward.toFixed(1) : DASH}</td>
                  <td className="txt"><span className={`badge ${s.status === 'active' ? 'green' : ''}`}>{s.status}</span></td>
                  <td className="txt">{s.exit_reason ?? DASH}</td>
                  <td>{fmtTime(s.exit_ts)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}
