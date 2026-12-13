import { useEffect, useRef, useState } from 'react';
import {
  ColorType,
  CrosshairMode,
  LineStyle,
  createChart,
  type IChartApi,
  type IPriceLine,
  type ISeriesApi,
  type UTCTimestamp,
} from 'lightweight-charts';
import { isNum, tfLabel } from '../../format';
import { GLOSSARY } from '../../glossary';
import { usePref } from '../../prefs';
import type { CandleStore } from '../../useLiveState';
import type { Candle, StateSnapshot, Zone } from '../../types';
import { Info } from './Info';
import { signalLevels } from './simpleUtil';

const TFS = [15, 60, 300, 900];
const BARS: Record<number, number> = { 15: 120, 60: 90, 300: 72, 900: 48 }; // how many bars to show initially
const TZ = -new Date().getTimezoneOffset() * 60;
const T = (ts: number) => (ts + TZ) as UTCTimestamp;
const UP = '#2ebd85';
const DOWN = '#f6465d';

const toBar = (c: Candle) => ({ time: T(c.start), open: c.open, high: c.high, low: c.low, close: c.close });
const zoneMid = (z: Zone | null | undefined) => (z ? (isNum(z.mid) ? z.mid : isNum(z.low) && isNum(z.high) ? (z.low + z.high) / 2 : null) : null);

interface Level { price: number; color: string; width: 1 | 2 | 3; style: LineStyle; title: string }

export function SimpleChart({ state, store }: { state: StateSnapshot | null; store: CandleStore }) {
  const [tf, setTf] = usePref<number>('btc.simple.tf', 60);
  const [keyLevels, setKeyLevels] = usePref<boolean>('btc.simple.levels', false);
  const [msg, setMsg] = useState('Loading chart…');
  const [loaded, setLoaded] = useState(0);

  const elRef = useRef<HTMLDivElement>(null);
  const chartRef = useRef<IChartApi | null>(null);
  const seriesRef = useRef<ISeriesApi<'Candlestick'> | null>(null);
  const loadedTf = useRef<number | null>(null);
  const lines = useRef<IPriceLine[]>([]);
  const linesKey = useRef('');
  const levelPrices = useRef<{ strike: number | null; others: number[] }>({ strike: null, others: [] });

  useEffect(() => {
    const el = elRef.current;
    if (!el) return;
    const chart = createChart(el, {
      autoSize: true,
      layout: { background: { type: ColorType.Solid, color: '#0b0e13' }, textColor: '#9aa4b8', fontFamily: 'ui-sans-serif, Segoe UI, Roboto, sans-serif', fontSize: 12 },
      grid: { vertLines: { color: '#10151d' }, horzLines: { color: '#151b26' } },
      crosshair: { mode: CrosshairMode.Normal },
      rightPriceScale: { borderColor: '#242b38', scaleMargins: { top: 0.1, bottom: 0.1 } },
      timeScale: { borderColor: '#242b38', timeVisible: true, secondsVisible: false, rightOffset: 4, barSpacing: 9 },
    });
    const series = chart.addCandlestickSeries({
      upColor: UP, downColor: DOWN, borderUpColor: UP, borderDownColor: DOWN, wickUpColor: UP, wickDownColor: DOWN,
      priceLineVisible: false, lastValueVisible: true,
      priceFormat: { type: 'price', precision: 0, minMove: 1 },
      // keep the strike (and nearby target/stop) inside the visible price range
      autoscaleInfoProvider: (orig: () => { priceRange: { minValue: number; maxValue: number } | null; margins?: unknown } | null) => {
        const r = orig();
        if (!r || !r.priceRange) return r;
        const { minValue, maxValue } = r.priceRange;
        const span = Math.max(maxValue - minValue, 1);
        let lo = minValue;
        let hi = maxValue;
        const { strike, others } = levelPrices.current;
        if (isNum(strike)) {
          lo = Math.min(lo, strike);
          hi = Math.max(hi, strike);
        }
        for (const p of others) {
          if (p > minValue - span * 2 && p < maxValue + span * 2) {
            lo = Math.min(lo, p);
            hi = Math.max(hi, p);
          }
        }
        return { ...r, priceRange: { minValue: lo, maxValue: hi } };
      },
    } as never);
    chartRef.current = chart;
    seriesRef.current = series;
    return () => {
      chart.remove();
      chartRef.current = null;
      seriesRef.current = null;
      lines.current = [];
      linesKey.current = '';
      loadedTf.current = null;
    };
  }, []);

  // load candles
  useEffect(() => {
    let cancelled = false;
    loadedTf.current = null;
    setMsg('Loading chart…');
    chartRef.current?.applyOptions({ timeScale: { secondsVisible: tf < 60 } });
    store
      .load(tf, 500, 'brti')
      .then((cs) => {
        if (cancelled || !seriesRef.current) return;
        seriesRef.current.setData(cs.map(toBar));
        const n = cs.length;
        const show = BARS[tf] ?? 90;
        chartRef.current?.timeScale().setVisibleLogicalRange({ from: Math.max(0, n - show), to: n + 4 });
        loadedTf.current = tf;
        linesKey.current = '';
        setMsg(n ? '' : 'No chart data yet');
        setLoaded((x) => x + 1);
      })
      .catch((e: unknown) => {
        if (!cancelled) setMsg(`Chart unavailable: ${e instanceof Error ? e.message : String(e)}`);
      });
    return () => {
      cancelled = true;
    };
  }, [tf, store]);

  // live candles
  useEffect(
    () =>
      store.subscribe((candleTf, c, src) => {
        if (candleTf !== loadedTf.current || src !== 'brti' || !seriesRef.current) return;
        try {
          seriesRef.current.update(toBar(c));
        } catch {
          /* out-of-order update */
        }
      }),
    [store],
  );

  // price lines: Strike always; Target/Stop only for an active signal; Support/Resistance only when toggled on
  const basis = state?.btc?.basis ?? 0;
  const strike = state?.market?.strike ?? null;
  const sig = state?.active_signals?.[0] ?? null;
  const { target, stop } = signalLevels(sig, basis);
  const sup = keyLevels ? zoneMid(state?.analysis?.nearest_support) : null;
  const res = keyLevels ? zoneMid(state?.analysis?.nearest_resistance) : null;
  const supP = isNum(sup) ? sup + basis : null; // analysis levels are in official BRTI prices (basis = 0)
  const resP = isNum(res) ? res + basis : null;

  useEffect(() => {
    const series = seriesRef.current;
    if (!series) return;
    const specs: Level[] = [];
    if (isNum(strike)) specs.push({ price: strike, color: '#5b9dff', width: 3, style: LineStyle.Solid, title: 'Strike' });
    if (isNum(target)) specs.push({ price: target, color: UP, width: 2, style: LineStyle.Dashed, title: 'Target' });
    if (isNum(stop)) specs.push({ price: stop, color: DOWN, width: 2, style: LineStyle.Dashed, title: 'Stop' });
    if (isNum(supP)) specs.push({ price: supP, color: '#6fae9f', width: 1, style: LineStyle.Dotted, title: 'Support' });
    if (isNum(resP)) specs.push({ price: resP, color: '#c98a8a', width: 1, style: LineStyle.Dotted, title: 'Resistance' });
    levelPrices.current = { strike: isNum(strike) ? strike : null, others: specs.filter((s) => s.title !== 'Strike').map((s) => s.price) };
    const key = JSON.stringify(specs);
    if (key === linesKey.current) return;
    linesKey.current = key;
    for (const pl of lines.current) {
      try {
        series.removePriceLine(pl);
      } catch {
        /* ignore */
      }
    }
    lines.current = specs.map((s) => series.createPriceLine({ price: s.price, color: s.color, lineWidth: s.width, lineStyle: s.style, axisLabelVisible: true, title: s.title }));
    chartRef.current?.priceScale('right').applyOptions({ autoScale: true });
  }, [strike, target, stop, supP, resP, loaded]);

  return (
    <section className="card s-chart">
      <div className="s-chart-bar">
        <div className="seg" role="group" aria-label="Chart timeframe">
          {TFS.map((t) => (
            <button key={t} className={t === tf ? 'on' : ''} onClick={() => setTf(t)}>{tfLabel(t)}</button>
          ))}
        </div>
        <span className="spacer" />
        <button className={`toggle ${keyLevels ? 'on' : ''}`} onClick={() => setKeyLevels((v) => !v)} aria-pressed={keyLevels}>
          <span className="sw" /> Key levels
        </button>
        <Info tip={GLOSSARY.keyLevels} align="right" />
      </div>
      <div className="s-chart-wrap">
        {msg && <div className="chart-msg">{msg}</div>}
        <div ref={elRef} className="chart-el" />
      </div>
    </section>
  );
}
