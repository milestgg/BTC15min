import { useEffect, useRef, useState } from 'react';
import { beepBuy, beepSell, claimOnce, desktopNotify, notifyPermission, requestNotifyPermission } from '../../alerts';
import { DASH, isNum } from '../../format';
import {
  alertKeyFor,
  BUY_BUFFER_CENTS,
  deriveFollowMode,
  STALE_AFTER_S,
  buyNotificationText,
  type BuyPlan,
  type FollowMode,
  type HoldingPlan,
  type SellEvent,
} from '../../followPlan';
import { plainExitReason, plainExplanations, plainHoldStart, plainReasons } from '../../plainEnglish';
import { usePref } from '../../prefs';
import { useNow } from '../../useLiveState';
import type { ExitAlert, PaperTrade, Signal, StateSnapshot } from '../../types';
import { cents, centsSigned, mmss, pct0 } from './simpleUtil';

const c = (x: number | null | undefined) => (isNum(x) ? cents(x) : DASH);

function AlertToggle({ on, onChange }: { on: boolean; onChange: (v: boolean) => void }) {
  const [perm, setPerm] = useState(notifyPermission());
  const click = async () => {
    if (on) return onChange(false);
    const p = await requestNotifyPermission();
    setPerm(p);
    beepBuy(); // also unlocks browser audio
    onChange(true);
  };
  return (
    <div className="f-alerts">
      <button className={`toggle ${on ? 'on' : ''}`} onClick={() => void click()} aria-pressed={on} title="Beeps (different for BUY and SELL NOW) and a desktop notification with the one-line instruction">
        <span className="sw" /> Sound + desktop alerts: {on ? 'ON' : 'OFF'}
      </button>
      {on && perm !== 'granted' && <span className="a-sub"> {perm === 'unsupported' ? 'Desktop notifications unsupported; sound only.' : 'Desktop notifications blocked or not allowed; sound only.'}</span>}
    </div>
  );
}

function Wait({ state, now }: { state: StateSnapshot | null; now: number }) {
  const reasons = plainReasons(state?.no_trade?.reasons, 2);
  const m = state?.market ?? null;
  const left = m ? m.close_ts - now : null;
  const disabled = state && !state.signals_enabled ? (state.disabled_reasons?.[0] ?? 'Signals are off until the data is reliable.') : null;
  return (
    <div className="action f-wait">
      <div className="f-state">WAIT</div>
      <div className="f-big">No trade — wait</div>
      <div className="a-main">{!state ? 'Connecting to the backend…' : disabled ?? reasons[0] ?? 'Nothing stands out yet — we keep watching.'}</div>
      {reasons.length > 1 && !disabled && <div className="a-sub">Also: {reasons.slice(1).join(' · ')}</div>}
      <div className="a-foot">{isNum(left) && left > 0 ? `Time left in this market: ${mmss(left)}` : 'Next market is about to start'}</div>
    </div>
  );
}

function Buy({ b, s }: { b: BuyPlan; s: Signal }) {
  const up = b.direction === 'UP';
  const why = plainExplanations(s.explanation, 3);
  return (
    <div className={`action f-buy ${up ? 'up' : 'down'} ${b.stale ? 'stale' : ''}`}>
      <div className="f-head">
        <div><div className="f-state">BUY</div><div className="f-big">{b.headline}</div></div>
        <div className={`f-age ${b.stale ? 'bad' : ''}`}>
          {b.stale
            ? `STALE — ${Math.floor(b.ageS)} s old (limit ${STALE_AFTER_S} s). Do NOT chase; wait for the next one.`
            : `Signal age ${Math.floor(b.ageS)} s · stale after ${STALE_AFTER_S} s`}
        </div>
      </div>
      <div className="f-contract">
        <b>{b.contractLine}</b>
        <span className="a-sub"> · closes {b.closeLocal} (UTC−6) / {b.closeEt} ET</span>
      </div>
      <div className="f-grid">
        <div className="f-tile"><span>Pay at most</span><b className="f-key">{c(b.maxPay)}</b></div>
        <div className="f-tile"><span>Contracts (${b.budget})</span><b>{b.contracts}</b></div>
        <div className="f-tile"><span>Take profit: sell when bid reaches</span><b className="pos">{c(b.takeProfit)}</b></div>
        <div className="f-tile"><span>STOP: sell at once if bid drops to</span><b className="neg">{c(b.stop)}</b></div>
      </div>
      <div className="f-note">Skip if the price is above {c(b.skipAbove)} — the move is already gone (ask {c(b.ask)} + {BUY_BUFFER_CENTS}¢).{b.stopDerived ? ' Stop computed here (50% of entry); the signal gave none.' : ''}</div>
      {why.length > 0 && (
        <details>
          <summary>Why this signal</summary>
          <ul className="a-reasons">{why.map((r, i) => <li key={i}>{r}</li>)}</ul>
        </details>
      )}
    </div>
  );
}

function Holding({ h, now }: { h: HoldingPlan; now: number }) {
  const up = h.direction === 'UP';
  const left = isNum(h.closeTs) ? h.closeTs - now : null;
  const pnlCls = !isNum(h.pnlCents) ? '' : h.pnlCents >= 0 ? 'pos' : 'neg';
  return (
    <div className={`action f-hold ${up ? 'up' : 'down'}`}>
      <div className="f-state">HOLDING</div>
      <div className="f-big">Hold your {h.direction} ({up ? 'YES' : 'NO'}) position</div>
      <div className="a-rows">
        <div className="a-row"><span>Entry (paper)</span><b>{c(h.entry)}</b></div>
        <div className="a-row"><span>Current bid (what you could sell at)</span><b>{c(h.bid)}</b></div>
        <div className="a-row"><span>P&L before fees</span><b className={pnlCls}>{isNum(h.pnlCents) ? `${centsSigned(h.pnlCents / 100)} · ${pct0(h.pnlPct, true)}` : DASH}</b></div>
        <div className="a-row"><span>To take-profit {c(h.takeProfit)}</span><b>{isNum(h.toTpCents) ? `${h.toTpCents <= 0 ? 'reached' : `${h.toTpCents.toFixed(1)}¢ away`}` : DASH}</b></div>
        <div className="a-row"><span>To stop {c(h.stop)}</span><b className={isNum(h.toStopCents) && h.toStopCents < 2 ? 'neg' : ''}>{isNum(h.toStopCents) ? `${h.toStopCents.toFixed(1)}¢ above` : DASH}</b></div>
      </div>
      <div className={`f-chip ${h.trailing ? 'on' : ''}`}>
        {h.trailing
          ? `PROFIT-RIDING ON — sell if the bid falls to ${c(h.trailBid)}${isNum(h.peakBid) ? ` (peak ${c(h.peakBid)})` : ''}`
          : 'Profit-riding not active yet (arms once the trade is comfortably in profit)'}
      </div>
      <div className={`f-chip ${h.holdToSettle ? 'on' : ''}`} title={plainHoldStart(null)}>
        {h.holdToSettle ? 'HOLD to settle: ON — keep it to the close unless the stop is hit' : 'HOLD to settle: off'}
      </div>
      <div className="f-hard">Hard stop: sell immediately if the bid drops to <b>{c(h.stop)}</b>.</div>
      <div className="a-foot">
        {isNum(left) && left > 0 ? `Market closes in ${mmss(left)}. ` : ''}Didn’t buy within {STALE_AFTER_S} s of the signal? Ignore this and wait for the next one.
      </div>
    </div>
  );
}

function SellNow({ e, sig, now, onDismiss }: { e: SellEvent; sig: Signal | null; now: number; onDismiss: () => void }) {
  const why = plainExitReason(e.reason, sig?.take_profit_pct, e.detail, sig?.stop_loss_pct);
  return (
    <div className="action f-sell" role="alert">
      <div className="f-big">SELL NOW</div>
      <div className="f-sellwhy">{why}</div>
      <div className="a-row"><span>Bid at the exit</span><b>{c(e.bid)}</b></div>
      <div className="f-sellnow">Sell your position now.</div>
      <div className="a-sub">{Math.max(0, Math.floor(now - e.ts))} s ago{sig ? ` · your ${sig.direction} (${sig.direction === 'UP' ? 'YES' : 'NO'}) contracts` : ''} · only if you bought this signal; otherwise ignore.</div>
      <button className="btn a-dismiss" onClick={onDismiss}>Got it — I sold</button>
    </div>
  );
}

function notifyFor(m: FollowMode): { kind: 'buy' | 'sell'; title: string; body: string } | null {
  if (m.kind === 'buy') return { kind: 'buy', title: `BUY ${m.buy.direction} (${m.buy.side})`, body: buyNotificationText(m.buy, c) };
  if (m.kind === 'sellnow') {
    return { kind: 'sell', title: 'SELL NOW', body: `SELL NOW — ${plainExitReason(m.sell.reason, m.signal?.take_profit_pct, m.sell.detail, m.signal?.stop_loss_pct)}. Bid ${c(m.sell.bid)}. Sell your position now.` };
  }
  return null;
}

export function ActionCard({ state, exitEvents, signalEvents, tradeEvents, primaryPolicy }: {
  state: StateSnapshot | null;
  exitEvents: ExitAlert[];
  signalEvents: Signal[];
  tradeEvents: Record<string, PaperTrade>;
  primaryPolicy?: string;
}) {
  const now = useNow(1000);
  const [dismissed, setDismissed] = useState<ReadonlySet<string>>(new Set());
  const [alertsOn, setAlertsOn] = usePref<boolean>('btc.follow.alerts', false);
  const mode = deriveFollowMode({ state, exitEvents, signalEvents, tradeEvents, now, dismissed, primaryPolicy });
  const key = alertKeyFor(mode, now);
  const modeRef = useRef(mode);
  modeRef.current = mode;

  // Fire each BUY / SELL NOW exactly once per browser tab session (ids persisted in sessionStorage).
  useEffect(() => {
    if (!alertsOn || !key) return;
    if (!claimOnce(key)) return;
    const n = notifyFor(modeRef.current);
    if (!n) return;
    if (n.kind === 'buy') beepBuy();
    else beepSell();
    desktopNotify(n.title, n.body);
  }, [alertsOn, key]);

  let body;
  if (mode.kind === 'sellnow') {
    body = <SellNow e={mode.sell} sig={mode.signal} now={now} onDismiss={() => setDismissed((p) => new Set(p).add(mode.sell.signalId))} />;
  } else if (mode.kind === 'buy') {
    body = <Buy b={mode.buy} s={mode.signal} />;
  } else if (mode.kind === 'holding') {
    body = <Holding h={mode.hold} now={now} />;
  } else {
    body = <Wait state={state} now={now} />;
  }
  return (
    <>
      <AlertToggle on={alertsOn} onChange={setAlertsOn} />
      {body}
    </>
  );
}
