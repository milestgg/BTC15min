import { useEffect, useState } from 'react';
import { api } from '../../api';
import { isNum } from '../../format';
import type { CandleStore } from '../../useLiveState';
import type { ConnStatus, ExitAlert, PaperTrade, Signal, StateSnapshot } from '../../types';
import { ActionCard } from './ActionCard';
import { BottomStrip, type AdvancedTab } from './BottomStrip';
import { ContractCards } from './ContractCards';
import { SimpleChart } from './SimpleChart';
import { SimpleHeader, type ViewMode } from './SimpleHeader';

export function SimpleView({ state, conn, store, exitEvents, signalEvents, tradeEvents, onView, onSettings, onSeeAll }: {
  state: StateSnapshot | null;
  conn: ConnStatus;
  store: CandleStore;
  exitEvents: ExitAlert[];
  signalEvents: Signal[];
  tradeEvents: Record<string, PaperTrade>;
  onView: (v: ViewMode) => void;
  onSettings: () => void;
  onSeeAll: (tab: AdvancedTab) => void;
}) {
  const [minScore, setMinScore] = useState(75);
  const [qty, setQty] = useState<number | null>(null);
  const [primaryPolicy, setPrimaryPolicy] = useState<string | undefined>(undefined);

  useEffect(() => {
    let off = false;
    api.config().then((c) => {
      if (off) return;
      const sc = c?.scanner;
      if (isNum(sc?.min_opportunity_score)) setMinScore(sc.min_opportunity_score);
      if (isNum(sc?.contracts_per_trade)) setQty(sc.contracts_per_trade);
      if (typeof c?.paper?.primary_policy === 'string') setPrimaryPolicy(c.paper.primary_policy);
    }).catch(() => undefined);
    return () => {
      off = true;
    };
  }, []);

  return (
    <div className="simple">
      <SimpleHeader state={state} conn={conn} view="simple" onView={onView} onSettings={onSettings} />
      <section className="s-top">
        <ActionCard state={state} exitEvents={exitEvents} signalEvents={signalEvents} tradeEvents={tradeEvents} primaryPolicy={primaryPolicy} />
      </section>
      <main className="s-main">
        <div className="s-left">
          <SimpleChart state={state} store={store} />
        </div>
        <div className="s-right-col">
          <ContractCards state={state} minScore={minScore} qty={qty} />
        </div>
      </main>
      <BottomStrip state={state} signalEvents={signalEvents} onSeeAll={onSeeAll} />
      <footer className="s-disclaimer">Signals from a paper-trading model with no proven edge yet. Robinhood prices and fees may differ from Kalshi's. Not financial advice.</footer>
    </div>
  );
}
