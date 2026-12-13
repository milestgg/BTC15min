import { useEffect, useMemo, useState } from 'react';
import { api, unwrapList } from '../../api';
import { isNum } from '../../format';
import { GLOSSARY } from '../../glossary';
import { plainExitReason, plainHeldResult, policyLabel } from '../../plainEnglish';
import type { PaperTrade, Signal, StateSnapshot } from '../../types';
import { Info } from './Info';
import { cents, clock, usdSigned } from './simpleUtil';

export type AdvancedTab = 'reversal' | 'scenarios' | 'paper' | 'history';

function useRemote<T>(load: () => Promise<T>, everyMs: number, initial: T): T {
  const [v, setV] = useState<T>(initial);
  useEffect(() => {
    let off = false;
    const run = () => load().then((r) => { if (!off) setV(r); }).catch(() => undefined);
    void run();
    const id = window.setInterval(() => void run(), everyMs);
    return () => {
      off = true;
      window.clearInterval(id);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [everyMs]);
  return v;
}

function signalLine(s: Signal, trade: PaperTrade | undefined): string {
  const head = `${clock(s.ts)} · BUY ${s.direction} ${cents(s.entry_ask)}`;
  if (trade && trade.status === 'closed' && trade.exit_reason === 'held_to_settlement') return `${head} → ${plainHeldResult(isNum(trade.pnl) ? trade.pnl > 0 : null).toLowerCase()} · ${usdSigned(trade.pnl)}`;
  if (trade && trade.status === 'closed' && isNum(trade.exit_price)) return `${head} → sold ${cents(trade.exit_price)} · ${usdSigned(trade.pnl)}`;
  if (trade && trade.status === 'open') return `${head} → ${trade.held_to_settle ? 'holding to settlement' : 'still open'}`;
  if (s.status === 'active') return `${head} → open now`;
  if (s.status === 'expired') return `${head} → market closed`;
  return `${head} → ${plainExitReason(s.exit_reason).toLowerCase()}`;
}

export function BottomStrip({ state, signalEvents, onSeeAll }: { state: StateSnapshot | null; signalEvents: Signal[]; onSeeAll: (tab: AdvancedTab) => void }) {
  const metrics = useRemote<Record<string, any> | null>(() => api.paperMetrics(), 15000, null);
  const trades = useRemote<PaperTrade[]>(() => api.paperTrades().then((r) => unwrapList<PaperTrade>(r, 'trades')), 15000, []);
  const history = useRemote<Signal[]>(() => api.signals(20).then((r) => unwrapList<Signal>(r, 'signals')), 10000, []);

  const last3 = useMemo(() => {
    const m = new Map<string, Signal>();
    for (const s of [...history, ...signalEvents, ...(state?.active_signals ?? [])]) if (s && s.id) m.set(s.id, s);
    return [...m.values()].sort((a, b) => b.ts - a.ts).slice(0, 3);
  }, [history, signalEvents, state?.active_signals]);
  const primary = typeof metrics?.primary_policy === 'string' ? metrics.primary_policy : 'full40';
  const byTrade = useMemo(
    () => new Map(trades.filter((t) => !t.policy || t.policy === 'default' || t.policy === primary).map((t) => [t.signal_id, t])),
    [trades, primary],
  );

  const n = isNum(metrics?.executable_trades) ? (metrics!.executable_trades as number) : 0;
  const win = isNum(metrics?.win_rate) ? Math.round((metrics!.win_rate as number) * 100) : null;
  const pnl = isNum(metrics?.net_pnl) ? (metrics!.net_pnl as number) : null;

  return (
    <footer className="s-bottom">
      <div className="sb-paper">
        <span className="sb-label">Paper ({policyLabel(typeof metrics?.primary_policy === 'string' ? metrics.primary_policy : 'full40').toLowerCase()}) <Info tip={GLOSSARY.paper} align="left" /></span>
        {n > 0 ? (
          <span>{n} trade{n === 1 ? '' : 's'} · {win !== null ? `${win}% win rate` : 'no win rate yet'} · <b className={isNum(pnl) && pnl >= 0 ? 'pos' : 'neg'}>{usdSigned(pnl)} net</b></span>
        ) : (
          <span className="muted">No paper trades yet</span>
        )}
      </div>
      <div className="sb-signals">
        <span className="sb-label">Recent signals</span>
        {last3.length ? last3.map((s) => <span key={s.id} className="sb-sig">{signalLine(s, byTrade.get(s.id))}</span>) : <span className="muted">None yet</span>}
      </div>
      <button className="linkbtn" onClick={() => onSeeAll('history')}>See all</button>
    </footer>
  );
}
