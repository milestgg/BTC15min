import { useEffect, useMemo, useState } from 'react';
import { api, ApiError } from '../api';
import { titleCase } from '../format';
import type { AlertPrefs } from './ScannerPanel';

type Cfg = Record<string, any>;
type FieldDef = { path: string[]; kind: 'num' | 'bool'; label: string };

const SCANNER_THRESH = ['min_reversal_score', 'min_opportunity_score', 'min_undervaluation', 'min_net_upside', 'max_spread', 'min_risk_reward', 'min_time_remaining_s', 'max_hold_s', 'min_entry_price', 'max_entry_price', 'contracts_per_trade', 'signal_cooldown_s'];
// Entry-timing gates (backend/opportunity_scanner/entry_gates.py): 0 / off = disabled
const ENTRY_BOOL = ['require_flow_alignment', 'require_confirmed_reversal', 'require_fv_low_above_ask'];
const ENTRY_NUM = ['contract_momentum_s', 'min_contract_momentum', 'btc_momentum_s', 'min_btc_momentum_atr', 'min_flow_obi', 'min_move_off_extreme_atr', 'min_fv_low_edge', 'min_invalidation_distance_atr', 'max_time_remaining_s'];
const PAPER_NUM = ['execution_delay_ms', 'dollars_per_trade', 'quantity', 'max_entry_slippage'];
const PAPER_BOOL = ['enabled', 'allow_partial'];

function getPath(o: Cfg | null, path: string[]): unknown {
  let cur: any = o;
  for (const p of path) {
    if (cur == null || typeof cur !== 'object') return undefined;
    cur = cur[p];
  }
  return cur;
}

function setPath(o: Cfg, path: string[], v: unknown): void {
  let cur = o;
  path.slice(0, -1).forEach((p) => {
    if (typeof cur[p] !== 'object' || cur[p] === null) cur[p] = {};
    cur = cur[p];
  });
  cur[path[path.length - 1]] = v;
}

function formatError(e: unknown): string {
  if (e instanceof ApiError) {
    const body = e.body as { detail?: unknown } | null;
    const d = body?.detail;
    if (Array.isArray(d)) {
      return d.map((x: any) => `${Array.isArray(x?.loc) ? x.loc.filter((l: unknown) => l !== 'body').join('.') : ''}: ${x?.msg ?? JSON.stringify(x)}`).join('\n');
    }
    return `${e.status}: ${e.message}`;
  }
  return e instanceof Error ? e.message : String(e);
}

export function SettingsDrawer({ onClose, alertPrefs, setAlertPrefs }: { onClose: () => void; alertPrefs: AlertPrefs; setAlertPrefs: (p: AlertPrefs) => void }) {
  const [orig, setOrig] = useState<Cfg | null>(null);
  const [draft, setDraft] = useState<Record<string, string | boolean>>({});
  const [loadErr, setLoadErr] = useState<string | null>(null);
  const [saveErr, setSaveErr] = useState<string | null>(null);
  const [saved, setSaved] = useState(false);
  const [busy, setBusy] = useState(false);

  const load = () => {
    setLoadErr(null);
    api.config().then((c) => { setOrig(c); setDraft({}); }).catch((e) => setLoadErr(formatError(e)));
  };
  useEffect(load, []);

  const sections = useMemo(() => {
    const cfg = orig ?? {};
    const keys = (path: string[]) => Object.keys((getPath(cfg, path) as object) ?? {});
    const num = (base: string[], ks: string[]): FieldDef[] => ks.filter((k) => getPath(cfg, [...base, k]) !== undefined).map((k) => ({ path: [...base, k], kind: 'num', label: titleCase(k) }));
    const bools = (base: string[], ks: string[]): FieldDef[] => ks.filter((k) => getPath(cfg, [...base, k]) !== undefined).map((k) => ({ path: [...base, k], kind: 'bool', label: titleCase(k) }));
    return [
      { title: 'Scanner thresholds', fields: num(['scanner'], SCANNER_THRESH) },
      { title: 'Entry-timing gates (0 / off = disabled)', fields: [...bools(['scanner'], ENTRY_BOOL), ...num(['scanner'], ENTRY_NUM)] },
      { title: 'Scanner weights', fields: num(['scanner', 'weights'], keys(['scanner', 'weights'])) },
      { title: 'Reversal weights (points)', fields: num(['reversal', 'weights'], keys(['reversal', 'weights'])) },
      { title: 'Reversal factors enabled', fields: bools(['reversal', 'enabled'], keys(['reversal', 'enabled'])) },
      { title: 'Paper trading', fields: [...bools(['paper'], PAPER_BOOL), ...num(['paper'], PAPER_NUM)] },
      { title: 'Alerts (server defaults)', fields: bools(['alerts'], ['desktop', 'audio']) },
    ];
  }, [orig]);

  const key = (p: string[]) => p.join('.');
  const valueOf = (f: FieldDef): string | boolean => {
    const k = key(f.path);
    if (k in draft) return draft[k];
    const v = getPath(orig, f.path);
    return f.kind === 'bool' ? Boolean(v) : v === undefined || v === null ? '' : String(v);
  };

  const { patch, changedKeys, invalid } = useMemo(() => {
    const p: Cfg = {};
    const ck = new Set<string>();
    const bad: string[] = [];
    for (const s of sections) {
      for (const f of s.fields) {
        const k = key(f.path);
        if (!(k in draft)) continue;
        const o = getPath(orig, f.path);
        if (f.kind === 'bool') {
          if (Boolean(draft[k]) !== Boolean(o)) { setPath(p, f.path, Boolean(draft[k])); ck.add(k); }
        } else {
          const n = Number(draft[k]);
          if (String(draft[k]).trim() === '' || !Number.isFinite(n)) { bad.push(k); continue; }
          if (n !== o) { setPath(p, f.path, n); ck.add(k); }
        }
      }
    }
    return { patch: p, changedKeys: ck, invalid: bad };
  }, [draft, sections, orig]);

  const save = async () => {
    setBusy(true);
    setSaveErr(null);
    setSaved(false);
    try {
      const res = await api.putConfig(patch);
      const a = (patch as { alerts?: Partial<AlertPrefs> }).alerts;
      if (a) setAlertPrefs({ ...alertPrefs, ...a });
      if (res && typeof res === 'object' && Object.keys(res).length > 2) { setOrig(res); setDraft({}); } else load();
      setSaved(true);
    } catch (e) {
      setSaveErr(formatError(e));
    } finally {
      setBusy(false);
    }
  };

  return (
    <>
      <div className="drawer-bg" onClick={onClose} />
      <aside className="drawer" role="dialog" aria-label="Settings">
        <div className="drawer-h">
          <b>Settings</b>
          <span className="spacer" />
          <button className="iconbtn" onClick={onClose}>✕</button>
        </div>
        <div className="drawer-b">
          {loadErr && <div className="err">Could not load config: {loadErr}</div>}
          {!orig && !loadErr && <div className="muted">Loading…</div>}
          {orig && sections.map((s) => s.fields.length > 0 && (
            <div key={s.title}>
              <div className="sub-h" style={{ marginTop: 14 }}>{s.title}</div>
              {s.fields.map((f) => {
                const k = key(f.path);
                const changed = changedKeys.has(k) || invalid.includes(k);
                return (
                  <div className="field" key={k}>
                    <label htmlFor={k} title={k}>{f.label}</label>
                    {f.kind === 'bool' ? (
                      <input id={k} type="checkbox" checked={Boolean(valueOf(f))} onChange={(e) => setDraft((d) => ({ ...d, [k]: e.target.checked }))} style={{ justifySelf: 'start', outline: changed ? '1px solid var(--amber)' : undefined }} />
                    ) : (
                      <input id={k} type="number" step="any" className={changed ? 'changed' : ''} value={String(valueOf(f))} onChange={(e) => setDraft((d) => ({ ...d, [k]: e.target.value }))} />
                    )}
                  </div>
                );
              })}
            </div>
          ))}
          <p className="note" style={{ marginTop: 14 }}>Only changed keys are sent (PUT /api/config, partial nested dict). Browser alert toggles (desktop/audio) are also in the Scanner panel and stored locally.</p>
          {invalid.length > 0 && <div className="err">Invalid number: {invalid.join(', ')}</div>}
          {saveErr && <div className="err">{saveErr}</div>}
          {saved && <div className="pos small">Saved and applied.</div>}
        </div>
        <div className="drawer-f">
          <span className="small muted">{changedKeys.size} change{changedKeys.size === 1 ? '' : 's'}</span>
          <span className="spacer" />
          <button className="btn" onClick={() => { setDraft({}); setSaveErr(null); setSaved(false); }} disabled={!Object.keys(draft).length}>Reset</button>
          <button className="btn primary" onClick={() => void save()} disabled={busy || changedKeys.size === 0 || invalid.length > 0}>{busy ? 'Saving…' : 'Save'}</button>
        </div>
      </aside>
    </>
  );
}
