import { useCallback, useEffect, useState } from 'react';
import { api, FIXTURE } from './api';
import { beep, desktopNotify } from './alerts';
import { ChartPanel } from './components/ChartPanel';
import { ContractPanel } from './components/ContractPanel';
import { PaperPanel } from './components/PaperPanel';
import { ReversalPanel } from './components/ReversalPanel';
import { ScannerPanel, SignalHistory, type AlertPrefs } from './components/ScannerPanel';
import { ScenarioPanel } from './components/ScenarioPanel';
import { SettingsDrawer } from './components/SettingsDrawer';
import { TopBar } from './components/TopBar';
import { SimpleView } from './components/simple/SimpleView';
import type { ViewMode } from './components/simple/SimpleHeader';
import { fmtCents, titleCase } from './format';
import { loadPref, usePref } from './prefs';
import { useLiveState } from './useLiveState';
import type { ExitAlert, Signal } from './types';

type Tab = 'reversal' | 'scenarios' | 'paper' | 'history';
const TABS: [Tab, string][] = [['reversal', 'Reversal analysis'], ['scenarios', 'Scenarios'], ['paper', 'Paper trading'], ['history', 'Signal history']];

export default function App() {
  const [alertPrefs, setAlertPrefs] = usePref<AlertPrefs>('btc.alerts', { desktop: true, audio: true });
  const [tab, setTab] = usePref<Tab>('btc.tab', 'reversal');
  const [view, setView] = usePref<ViewMode>('btc.view', 'simple');
  const [settingsOpen, setSettingsOpen] = useState(false);

  // Use server defaults for alerts only when the user has no stored preference.
  useEffect(() => {
    let stored = false;
    try {
      stored = localStorage.getItem('btc.alerts') !== null;
    } catch {
      stored = false;
    }
    if (stored) return;
    api.config().then((c) => {
      const a = c?.alerts;
      if (a && typeof a === 'object') setAlertPrefs({ desktop: Boolean(a.desktop), audio: Boolean(a.audio) });
    }).catch(() => undefined);
  }, [setAlertPrefs]);

  const onSignal = useCallback((s: Signal) => {
    if (loadPref<string>('btc.view', 'simple') !== 'advanced') return; // Simple view has its own opt-in alerts
    const p = loadPref<AlertPrefs>('btc.alerts', { desktop: true, audio: true });
    if (p.audio) beep('signal');
    if (p.desktop) desktopNotify(`${s.direction} signal`, `${titleCase(s.setup_type)} · entry ${fmtCents(s.entry_ask)} · score ${s.opportunity_score.toFixed(0)}`);
  }, []);
  const onExit = useCallback((a: ExitAlert) => {
    if (loadPref<string>('btc.view', 'simple') !== 'advanced') return;
    const p = loadPref<AlertPrefs>('btc.alerts', { desktop: true, audio: true });
    if (p.audio) beep('exit');
    if (p.desktop) desktopNotify('Exit alert', `${a.reason}: ${a.detail}`);
  }, []);

  const { state, conn, store, signalEvents, exitEvents, tradeEvents } = useLiveState({ onSignal, onExit });

  if (view !== 'advanced') {
    return (
      <>
        <SimpleView
          state={state}
          conn={conn}
          store={store}
          exitEvents={exitEvents}
          signalEvents={signalEvents}
          tradeEvents={tradeEvents}
          onView={setView}
          onSettings={() => setSettingsOpen(true)}
          onSeeAll={(t) => {
            setTab(t);
            setView('advanced');
          }}
        />
        {settingsOpen && <SettingsDrawer onClose={() => setSettingsOpen(false)} alertPrefs={alertPrefs} setAlertPrefs={setAlertPrefs} />}
      </>
    );
  }

  return (
    <div className="app">
      <TopBar state={state} conn={conn} onSettings={() => setSettingsOpen(true)} view={view} onView={setView} />
      {FIXTURE && <div className="banner info">Showing built-in FIXTURE data (?fixture=1) — not connected to the backend.</div>}
      <div className="main">
        <div className="left">
          <ChartPanel state={state} store={store} />
        </div>
        <div className="right-col">
          <ScannerPanel state={state} exitEvents={exitEvents} alertPrefs={alertPrefs} setAlertPrefs={setAlertPrefs} />
          <ContractPanel state={state} />
        </div>
      </div>
      <div className="bottom">
        <div className="card">
          <div className="tabs">
            {TABS.map(([k, label]) => (
              <button key={k} className={tab === k ? 'on' : ''} onClick={() => setTab(k)}>{label}</button>
            ))}
          </div>
          <div className="card-b">
            {tab === 'reversal' && <ReversalPanel state={state} />}
            {tab === 'scenarios' && <ScenarioPanel state={state} />}
            {tab === 'paper' && <PaperPanel state={state} tradeEvents={tradeEvents} />}
            {tab === 'history' && <SignalHistory state={state} signalEvents={signalEvents} />}
          </div>
        </div>
      </div>
      {settingsOpen && <SettingsDrawer onClose={() => setSettingsOpen(false)} alertPrefs={alertPrefs} setAlertPrefs={setAlertPrefs} />}
    </div>
  );
}
