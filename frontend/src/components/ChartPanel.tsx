import { useEffect, useMemo, useRef, useState } from 'react';
import {
  ColorType,
  CrosshairMode,
  LineStyle,
  createChart,
  type IChartApi,
  type IPriceLine,
  type ISeriesApi,
  type SeriesMarker,
  type Time,
  type UTCTimestamp,
} from 'lightweight-charts';
import { isNum, tfLabel } from '../format';
import { usePref } from '../prefs';
import type { CandleStore } from '../useLiveState';
import type { Candle, ContractEvaluation, OverlayPoint, PriceSource, StateSnapshot, StructureState } from '../types';
import { BandsPrimitive, type BandRect } from './chartPrimitives';

const TFS = [1, 5, 15, 60, 300, 900];
const TZ = -new Date().getTimezoneOffset() * 60; // show local time on the axis
const T = (ts: number) => (ts + TZ) as UTCTimestamp;

const GREEN = '#26a69a';
const RED = '#ef5350';

const TOGGLES = [
  ['vwap', 'VWAP', '#f0b429'],
  ['ema9', 'EMA9', '#4c8dff'],
  ['ema21', 'EMA21', '#c678dd'],
  ['zones', 'S/R zones', '#8590a6'],
  ['fvg', 'FVG', '#7cc5a8'],
  ['sweeps', 'Sweeps', '#f0b429'],
  ['structure', 'Structure', '#9b7bff'],
  ['strike', 'Strike', '#4c8dff'],
  ['targets', 'Target/Invalid.', '#26a69a'],
  ['liquidity', 'Liquidity', '#d19a66'],
] as const;
type ToggleKey = (typeof TOGGLES)[number][0];
const DEFAULT_TOGGLES: Record<ToggleKey, boolean> = {
  vwap: true, ema9: true, ema21: true, zones: true, fvg: true, sweeps: true, structure: true, strike: true, targets: true, liquidity: true,
};

function hexA(hex: string, a: number): string {
  const n = parseInt(hex.slice(1), 16);
  return `rgba(${(n >> 16) & 255},${(n >> 8) & 255},${n & 255},${a.toFixed(3)})`;
}

function toBar(c: Candle) {
  return { time: T(c.start), open: c.open, high: c.high, low: c.low, close: c.close };
}

function pickStructure(structure: Record<string, StructureState> | undefined, tf: number): StructureState | null {
  if (!structure) return null;
  const keys = Object.keys(structure).map(Number).filter((k) => Number.isFinite(k));
  if (!keys.length) return null;
  if (structure[String(tf)]) return structure[String(tf)];
  keys.sort((a, b) => Math.abs(Math.log(a / tf)) - Math.abs(Math.log(b / tf)));
  return structure[String(keys[0])];
}

function bestEval(state: StateSnapshot | null): ContractEvaluation | null {
  const a = state?.contracts?.UP;
  const b = state?.contracts?.DOWN;
  const list = [a, b].filter((x): x is ContractEvaluation => !!x);
  if (!list.length) return null;
  list.sort((x, y) => Number(y.qualifies) - Number(x.qualifies) || y.opportunity_score - x.opportunity_score);
  return list[0];
}

function emaStep(arr: OverlayPoint[], c: Candle, period: number): OverlayPoint | null {
  const k = 2 / (period + 1);
  const last = arr[arr.length - 1];
  let prev: number | undefined;
  if (last && last.time === c.start) prev = arr.length > 1 ? arr[arr.length - 2].value : undefined;
  else prev = last?.value;
  const value = prev === undefined ? c.close : prev + (c.close - prev) * k;
  const pt = { time: c.start, value };
  if (last && last.time === c.start) arr[arr.length - 1] = pt;
  else if (!last || c.start > last.time) arr.push(pt);
  else return null;
  return pt;
}

export function ChartPanel({ state, store }: { state: StateSnapshot | null; store: CandleStore }) {
  const [tf, setTf] = usePref<number>('btc.chart.tf', 60);
  const [source, setSource] = usePref<PriceSource>('btc.chart.source.v2', 'brti') // v2: an old stored 'coinbase' choice must not stick; BRTI is the only default;
  const [toggles, setToggles] = usePref<Record<ToggleKey, boolean>>('btc.chart.toggles', DEFAULT_TOGGLES);
  const [msg, setMsg] = useState<string>('Loading candles…');
  const [loaded, setLoaded] = useState(0); // bump when candle data (re)loaded so annotations can re-snap

  const elRef = useRef<HTMLDivElement>(null);
  const chartRef = useRef<IChartApi | null>(null);
  const candleRef = useRef<ISeriesApi<'Candlestick'> | null>(null);
  const lineRefs = useRef<Record<'vwap' | 'ema9' | 'ema21', ISeriesApi<'Line'> | null>>({ vwap: null, ema9: null, ema21: null });
  const avgRef = useRef<ISeriesApi<'Line'> | null>(null);
  const loadedSrc = useRef<PriceSource | null>(null);
  const lastAvgTs = useRef<number>(0);
  const [legend, setLegend] = useState<string>('');
  const primRef = useRef<BandsPrimitive | null>(null);
  const priceLines = useRef<IPriceLine[]>([]);
  const linesKey = useRef('');
  const markersKey = useRef('');
  const loadedTf = useRef<number | null>(null);
  const overlayData = useRef<Record<'ema9' | 'ema21', OverlayPoint[]>>({ ema9: [], ema21: [] });

  // --- mount chart ---
  useEffect(() => {
    const el = elRef.current;
    if (!el) return;
    const chart = createChart(el, {
      autoSize: true,
      layout: { background: { type: ColorType.Solid, color: '#0b0e13' }, textColor: '#8590a6', fontFamily: 'ui-monospace, Consolas, monospace', fontSize: 11 },
      grid: { vertLines: { color: '#141922' }, horzLines: { color: '#141922' } },
      crosshair: { mode: CrosshairMode.Normal },
      rightPriceScale: { borderColor: '#242b38', scaleMargins: { top: 0.08, bottom: 0.08 } },
      timeScale: { borderColor: '#242b38', timeVisible: true, secondsVisible: false, rightOffset: 6 },
    });
    const candles = chart.addCandlestickSeries({
      upColor: GREEN, downColor: RED, borderUpColor: GREEN, borderDownColor: RED, wickUpColor: GREEN, wickDownColor: RED,
      priceLineVisible: true, lastValueVisible: true,
    });
    const mkLine = (color: string, w: 1 | 2) => chart.addLineSeries({ color, lineWidth: w, priceLineVisible: false, lastValueVisible: false, crosshairMarkerVisible: false });
    lineRefs.current = { vwap: mkLine('#f0b429', 2), ema9: mkLine('#4c8dff', 1), ema21: mkLine('#c678dd', 1) };
    avgRef.current = chart.addLineSeries({
      color: '#ffffff', lineWidth: 1, lineStyle: LineStyle.Solid, priceLineVisible: false, lastValueVisible: true,
      crosshairMarkerVisible: false, title: 'BRTI 60s avg (official)', visible: false,
    });
    const prim = new BandsPrimitive();
    candles.attachPrimitive(prim);
    chartRef.current = chart;
    candleRef.current = candles;
    primRef.current = prim;
    return () => {
      chart.remove();
      chartRef.current = null;
      candleRef.current = null;
      primRef.current = null;
      lineRefs.current = { vwap: null, ema9: null, ema21: null };
      avgRef.current = null;
      loadedSrc.current = null;
      priceLines.current = [];
      linesKey.current = '';
      markersKey.current = '';
      loadedTf.current = null;
    };
  }, []);

  const applyOverlays = (tfNow: number, src: PriceSource) => {
    const o = store.getOverlays(tfNow, src);
    const conv = (pts: OverlayPoint[]) => pts.filter((p) => isNum(p?.value)).map((p) => ({ time: T(p.time), value: p.value }));
    lineRefs.current.vwap?.setData(conv(o.vwap));
    lineRefs.current.ema9?.setData(conv(o.ema9));
    lineRefs.current.ema21?.setData(conv(o.ema21));
    overlayData.current = { ema9: o.ema9.slice(), ema21: o.ema21.slice() };
    if (src === 'brti') {
      const pts = store.getResponse(tfNow, src)?.brti_avg60 ?? [];
      avgRef.current?.setData(pts.filter((p) => isNum(p.value)).map((p) => ({ time: T(p.time), value: p.value })));
      lastAvgTs.current = pts.length ? pts[pts.length - 1].time : 0;
    } else {
      avgRef.current?.setData([]);
    }
    avgRef.current?.applyOptions({ visible: src === 'brti' });
    const r = store.getResponse(tfNow, src);
    if (src === 'brti') {
      const ps = r?.meta?.price_source === 'official_raw' ? 'official raw 1 s BRTI prints' : 'official raw feed currently unavailable (needs a Kalshi API key / connection)';
      const back = r?.meta?.backfilled_from ? ` · history rebuilt from recorded official prints since ${new Date(r.meta.backfilled_from * 1000).toLocaleTimeString()} (gaps stay gaps)` : '';
      setLegend(`Official BRTI candles from ${ps}${back} · white line = Kalshi 60 s BRTI average (cross-check only) · no volume`);
    } else {
      setLegend('Coinbase BTC-USD exchange candles (not used for settlement or any decision) · analysis levels are in official BRTI prices and are hidden here');
    }
  };

  // --- load candles on tf change ---
  useEffect(() => {
    let cancelled = false;
    loadedTf.current = null;
    loadedSrc.current = null;
    setMsg('Loading candles…');
    chartRef.current?.applyOptions({ timeScale: { secondsVisible: tf < 60 } });
    store
      .load(tf, 500, source)
      .then((cs) => {
        if (cancelled || !candleRef.current) return;
        candleRef.current.setData(cs.map(toBar));
        applyOverlays(tf, source);
        chartRef.current?.timeScale().fitContent();
        loadedTf.current = tf;
        loadedSrc.current = source;
        markersKey.current = '';
        linesKey.current = '';
        setMsg(cs.length ? '' : 'No candles returned for this timeframe yet');
        setLoaded((n) => n + 1);
      })
      .catch((e: unknown) => {
        if (!cancelled) setMsg(`Candles unavailable: ${e instanceof Error ? e.message : String(e)}`);
      });
    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [tf, source, store]);

  // --- live candle updates ---
  useEffect(() => {
    return store.subscribe((candleTf, c, src) => {
      if (candleTf !== loadedTf.current || src !== loadedSrc.current || !candleRef.current) return;
      try {
        candleRef.current.update(toBar(c));
        for (const [key, period] of [['ema9', 9], ['ema21', 21]] as const) {
          const pt = emaStep(overlayData.current[key], c, period);
          if (pt) lineRefs.current[key]?.update({ time: T(pt.time), value: pt.value });
        }
      } catch {
        /* out-of-order update; ignored */
      }
    });
  }, [store]);

  // --- refresh overlays (VWAP/EMA) every 15 s ---
  useEffect(() => {
    const id = window.setInterval(() => {
      const cur = loadedTf.current;
      const src = loadedSrc.current;
      if (cur === null || src === null) return;
      store
        .load(cur, 500, src)
        .then(() => {
          if (loadedTf.current === cur && loadedSrc.current === src) applyOverlays(cur, src);
        })
        .catch(() => undefined);
    }, 15000);
    return () => window.clearInterval(id);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [store]);

  // --- live official 60 s average point (from the state stream) ---
  const avgTs = state?.btc?.brti_avg60_ts ?? null;
  const avgVal = state?.btc?.brti_avg60 ?? null;
  useEffect(() => {
    if (source !== 'brti' || loadedSrc.current !== 'brti' || !isNum(avgTs) || !isNum(avgVal) || avgTs <= lastAvgTs.current) return;
    lastAvgTs.current = avgTs;
    try {
      avgRef.current?.update({ time: T(avgTs), value: avgVal });
    } catch {
      /* ignore */
    }
  }, [avgTs, avgVal, source]);

  // --- overlay visibility ---
  useEffect(() => {
    lineRefs.current.vwap?.applyOptions({ visible: toggles.vwap });
    lineRefs.current.ema9?.applyOptions({ visible: toggles.ema9 });
    lineRefs.current.ema21?.applyOptions({ visible: toggles.ema21 });
  }, [toggles.vwap, toggles.ema9, toggles.ema21]);

  const isBrti = source === 'brti';
  // Everything (levels, zones, FVGs, targets, signals) is computed on the OFFICIAL BRTI, so there is no shift. On the Advanced
  // Coinbase candles these BRTI-space overlays would be on the wrong scale, so they are hidden there.
  const analysis = isBrti ? (state?.analysis ?? null) : null;
  const rawStrike = state?.market?.strike ?? null;
  const basis = 0;
  const sh = 0;
  const strike = isBrti ? rawStrike : null;
  const price = isBrti ? (state?.btc?.price ?? null) : (state?.btc?.coinbase_price ?? state?.btc?.price ?? null);

  // --- bands (zones + FVGs) ---
  const bands = useMemo<BandRect[]>(() => {
    const out: BandRect[] = [];
    if (!analysis) return out;
    if (toggles.zones) {
      for (const z of analysis.zones ?? []) {
        if (!isNum(z.low) || !isNum(z.high)) continue;
        const base = z.kind === 'support' ? GREEN : RED;
        const s = Math.max(0, Math.min(100, z.strength ?? 0)) / 100;
        out.push({
          t0: null, t1: null, p0: z.low + sh, p1: z.high + sh, fill: hexA(base, 0.06 + 0.26 * s), stroke: hexA(base, 0.25 + 0.4 * s),
          label: `${z.kind === 'support' ? 'S' : 'R'} ${z.strength.toFixed(0)} · ${tfLabel(z.timeframe)}${z.sources?.length ? ' · ' + z.sources.join('/') : ''}`,
          labelColor: hexA(base, 0.9),
        });
      }
    }
    if (toggles.fvg) {
      for (const f of analysis.fvgs ?? []) {
        if (f.invalidated || !f.active) continue;
        const base = f.direction === 'bullish' ? GREEN : RED;
        out.push({
          t0: T(f.created_ts), t1: null, p0: f.bottom + sh, p1: f.top + sh, fill: hexA(base, 0.1), stroke: hexA(base, 0.35), dash: [4, 3],
          label: `FVG ${tfLabel(f.timeframe)} ${f.fill_pct.toFixed(0)}%`, labelColor: hexA(base, 0.85),
        });
      }
    }
    return out;
  }, [analysis, toggles.zones, toggles.fvg, sh]);

  useEffect(() => {
    primRef.current?.setRects(bands);
  }, [bands]);

  // --- price lines ---
  useEffect(() => {
    const series = candleRef.current;
    if (!series) return;
    const specs: { price: number; color: string; width: 1 | 2 | 3; style: LineStyle; title: string }[] = [];
    if (toggles.strike && isNum(strike)) specs.push({ price: strike, color: '#4c8dff', width: 3, style: LineStyle.Solid, title: 'Strike (official floor_strike)' });
    if (toggles.targets) {
      const sig = state?.active_signals?.[0];
      let tgt: number | null | undefined, inv: number | null | undefined, who = '';
      if (sig) {
        // signal levels are already in official BRTI prices
        tgt = isNum(sig.btc_target) ? sig.btc_target + sh : sig.btc_target;
        inv = isNum(sig.btc_invalidation) ? sig.btc_invalidation + sh : sig.btc_invalidation;
        who = ` (${sig.direction} signal)`;
      } else {
        // contract evaluations arrive in BRTI terms
        const ev = bestEval(state);
        const back = basis;
        tgt = isNum(ev?.btc_target) ? ev!.btc_target! - back : ev?.btc_target;
        inv = isNum(ev?.btc_invalidation) ? ev!.btc_invalidation! - back : ev?.btc_invalidation;
        who = ev ? ` (${ev.direction})` : '';
      }
      if (isNum(tgt)) specs.push({ price: tgt, color: GREEN, width: 2, style: LineStyle.Dashed, title: `Target${who}` });
      if (isNum(inv)) specs.push({ price: inv, color: RED, width: 2, style: LineStyle.Dashed, title: `Invalidation${who}` });
    }
    if (toggles.liquidity) {
      for (const l of analysis?.liquidity_levels ?? []) {
        if (l.swept || !isNum(l.price)) continue;
        specs.push({ price: l.price + sh, color: '#d19a66', width: 1, style: LineStyle.Dotted, title: `${l.side === 'buy_side' ? 'BSL' : 'SSL'} ${l.kind.replace(/_/g, ' ')}` });
      }
    }
    const key = JSON.stringify(specs);
    if (key === linesKey.current) return;
    linesKey.current = key;
    for (const pl of priceLines.current) {
      try {
        series.removePriceLine(pl);
      } catch {
        /* ignore */
      }
    }
    priceLines.current = specs.map((s) =>
      series.createPriceLine({ price: s.price, color: s.color, lineWidth: s.width, lineStyle: s.style, axisLabelVisible: true, title: s.title }),
    );
  }, [state, analysis, strike, rawStrike, sh, isBrti, toggles.strike, toggles.targets, toggles.liquidity, loaded]);

  // --- markers ---
  useEffect(() => {
    const series = candleRef.current;
    if (!series) return;
    const first = store.get(tf, source)[0]?.start ?? 0;
    const snap = (ts: number) => T(Math.floor(ts / tf) * tf);
    const ms: SeriesMarker<Time>[] = [];
    if (analysis && toggles.sweeps) {
      for (const s of analysis.sweeps ?? []) {
        if (s.ts < first) continue;
        const bull = s.direction === 'bullish';
        const color = s.status === 'failed' ? '#566178' : bull ? GREEN : RED;
        const label = s.status === 'confirmed' ? `Sweep ✓ ${s.quality.toFixed(0)}` : s.status === 'pending' ? 'Sweep? (pending)' : 'Sweep ✗ failed';
        ms.push({
          time: snap(s.ts), position: bull ? 'belowBar' : 'aboveBar', color,
          shape: s.status === 'confirmed' ? (bull ? 'arrowUp' : 'arrowDown') : s.status === 'pending' ? 'circle' : 'square', text: label,
        });
      }
    }
    if (analysis && toggles.structure) {
      const st = pickStructure(analysis.structure, tf);
      if (st) {
        for (const sp of st.swings ?? []) {
          if (!sp.label || sp.ts < first) continue;
          ms.push({ time: snap(sp.ts), position: sp.kind === 'high' ? 'aboveBar' : 'belowBar', color: '#8a93a8', shape: 'circle', size: 0.4, text: sp.label });
        }
        for (const ev of st.events ?? []) {
          if (ev.ts < first) continue;
          ms.push({
            time: snap(ev.ts), position: ev.direction === 'bullish' ? 'belowBar' : 'aboveBar', color: ev.kind === 'CHoCH' ? '#c678dd' : '#4c8dff', shape: 'square', size: 0.6,
            text: `${ev.kind} ${ev.direction === 'bullish' ? '↑' : '↓'}${st.timeframe !== tf ? ' ' + tfLabel(st.timeframe) : ''}`,
          });
        }
      }
    }
    ms.sort((a, b) => (a.time as number) - (b.time as number));
    const key = JSON.stringify(ms);
    if (key === markersKey.current) return;
    markersKey.current = key;
    try {
      series.setMarkers(ms);
    } catch {
      /* ignore */
    }
  }, [analysis, toggles.sweeps, toggles.structure, tf, source, store, loaded]);

  const stTf = pickStructure(analysis?.structure, tf)?.timeframe;

  return (
    <section className="card">
      <div className="chart-toolbar">
        <div className="seg" role="group" aria-label="Timeframe">
          {TFS.map((t) => (
            <button key={t} className={t === tf ? 'on' : ''} onClick={() => setTf(t)}>{tfLabel(t)}</button>
          ))}
        </div>
        <div className="seg" role="group" aria-label="Price source" title="Price source for the candles. Kalshi settles on BRTI (CF Benchmarks), not Coinbase.">
          <button className={isBrti ? 'on' : ''} onClick={() => setSource('brti')}>Official BRTI</button>
          <button className={!isBrti ? 'on' : ''} onClick={() => setSource('coinbase')} title="Advanced: Coinbase exchange candles. Not used for settlement or for any decision.">Advanced: Coinbase (not used for settlement)</button>
        </div>
        <span className="spacer" />
        {TOGGLES.filter(([k]) => !(isBrti && k === 'vwap')).map(([k, label, color]) => (
          <button key={k} className={`toggle ${toggles[k] ? 'on' : ''}`} style={toggles[k] ? { color } : undefined} onClick={() => setToggles((p) => ({ ...p, [k]: !p[k] }))} title={`Toggle ${label}`}>
            <span className="sw" />
            <span style={{ color: toggles[k] ? 'var(--text)' : undefined }}>{label}</span>
          </button>
        ))}
      </div>
      <div className="chart-wrap">
        {msg && <div className="chart-msg">{msg}</div>}
        <div className="chart-legend" data-testid="chart-legend">
          {legend}
          {isBrti && analysis ? ' · levels, zones, FVGs and targets are computed on these official BRTI prices (no offset)' : ''}
        </div>
        {!msg && toggles.structure && stTf !== undefined && stTf !== tf && <div className="chart-msg">Structure shown from {tfLabel(stTf)} (nearest available)</div>}
        <div ref={elRef} className="chart-el" />
      </div>
      <div className="small faint" style={{ padding: '3px 10px', borderTop: '1px solid var(--border)' }}>
        {isBrti
          ? (isNum(price) ? `Official BRTI ${price.toFixed(2)} (raw 1 s print). ` : 'Official BRTI price unavailable: signals are off. ') + `Strike line = official Kalshi floor_strike ${isNum(rawStrike) ? rawStrike.toFixed(2) : '—'} (60 s BRTI average before open). Zones/FVG/liquidity/targets are computed on the official BRTI.`
          : `Coinbase ${isNum(price) ? price.toFixed(2) : '—'} (flow reference only; not the price Kalshi settles on). Strike, levels and signals are in official BRTI prices and are not drawn on this scale.`}
        {' '}Faint rectangles: FVG. Hollow-style circle marker = pending sweep.
      </div>
    </section>
  );
}
