import { useCallback, useEffect, useRef, useState } from 'react';
import { api, FIXTURE } from './api';
import { fixtureState } from './mock/sampleState';
import type { Candle, CandlesResponse, ConnStatus, ExitAlert, OverlayPoint, PaperTrade, PriceSource, Signal, StateSnapshot, WsMessage } from './types';

export interface Overlays {
  vwap: OverlayPoint[];
  ema9: OverlayPoint[];
  ema21: OverlayPoint[];
}

/** Per-timeframe candle store fed by REST (initial) and WS "candle" messages. Not React state: the chart subscribes. */
export class CandleStore {
  private data = new Map<string, Candle[]>();
  private overlays = new Map<string, Overlays>();
  private meta = new Map<string, CandlesResponse>();
  private listeners = new Set<(tf: number, c: Candle, source: PriceSource) => void>();

  private k(tf: number, source: PriceSource) {
    return `${source}:${tf}`;
  }
  get(tf: number, source: PriceSource = 'brti'): Candle[] {
    return this.data.get(this.k(tf, source)) ?? [];
  }
  getOverlays(tf: number, source: PriceSource = 'brti'): Overlays {
    return this.overlays.get(this.k(tf, source)) ?? { vwap: [], ema9: [], ema21: [] };
  }
  getResponse(tf: number, source: PriceSource): CandlesResponse | undefined {
    return this.meta.get(this.k(tf, source));
  }
  set(tf: number, candles: Candle[], overlays?: Partial<Overlays>, source: PriceSource = 'brti') {
    this.data.set(this.k(tf, source), candles.slice().sort((a, b) => a.start - b.start));
    if (overlays) this.overlays.set(this.k(tf, source), { vwap: overlays.vwap ?? [], ema9: overlays.ema9 ?? [], ema21: overlays.ema21 ?? [] });
  }
  upsert(tf: number, c: Candle, source: PriceSource = 'brti') {
    const arr = this.data.get(this.k(tf, source));
    if (!arr) return; // not loaded yet; the REST load will include it
    const last = arr[arr.length - 1];
    if (!last || c.start > last.start) arr.push(c);
    else if (c.start === last.start) arr[arr.length - 1] = c;
    else {
      const i = arr.findIndex((x) => x.start === c.start);
      if (i >= 0) arr[i] = c;
      else return;
    }
    if (arr.length > 2000) arr.splice(0, arr.length - 2000);
    this.listeners.forEach((l) => l(tf, c, source));
  }
  subscribe(cb: (tf: number, c: Candle, source: PriceSource) => void) {
    this.listeners.add(cb);
    return () => {
      this.listeners.delete(cb);
    };
  }
  async load(tf: number, limit = 500, source: PriceSource = 'brti'): Promise<Candle[]> {
    const r = await api.candles(tf, limit, source);
    const cs = Array.isArray(r?.candles) ? r.candles : [];
    this.set(tf, cs, r?.overlays ?? {}, source);
    this.meta.set(this.k(tf, source), r);
    return this.get(tf, source);
  }
}

export interface LiveHandlers {
  onSignal?: (s: Signal) => void;
  onExit?: (a: ExitAlert) => void;
}

export function useLiveState(handlers: LiveHandlers) {
  const [state, setState] = useState<StateSnapshot | null>(null);
  const [conn, setConn] = useState<ConnStatus>(FIXTURE ? 'fixture' : 'connecting');
  const [lastMsgAt, setLastMsgAt] = useState<number>(0);
  const [signalEvents, setSignalEvents] = useState<Signal[]>([]);
  const [exitEvents, setExitEvents] = useState<ExitAlert[]>([]);
  const [tradeEvents, setTradeEvents] = useState<Record<string, PaperTrade>>({});
  const storeRef = useRef<CandleStore>(new CandleStore());
  const handlersRef = useRef(handlers);
  handlersRef.current = handlers;
  const seenSignals = useRef(new Set<string>());
  const seenExits = useRef(new Set<string>());

  const handleMessage = useCallback((m: WsMessage) => {
    setLastMsgAt(Date.now());
    switch (m.type) {
      case 'state':
        if (m.data) setState(m.data);
        break;
      case 'candle':
        if (m.data) storeRef.current.upsert(m.tf, m.data, m.source ?? 'coinbase');
        break;
      case 'signal': {
        const s = m.data;
        if (!s) break;
        setSignalEvents((prev) => [s, ...prev.filter((x) => x.id !== s.id)].slice(0, 200));
        if (!seenSignals.current.has(s.id)) {
          seenSignals.current.add(s.id);
          handlersRef.current.onSignal?.(s);
        }
        break;
      }
      case 'exit_alert': {
        const a = m.data;
        if (!a) break;
        const key = `${a.signal_id}|${a.reason}|${a.ts}`;
        setExitEvents((prev) => [a, ...prev].slice(0, 200));
        if (!seenExits.current.has(key)) {
          seenExits.current.add(key);
          handlersRef.current.onExit?.(a);
        }
        break;
      }
      case 'paper_trade':
        if (m.data) setTradeEvents((prev) => ({ ...prev, [m.data.id]: m.data }));
        break;
    }
  }, []);

  useEffect(() => {
    if (FIXTURE) {
      setState(fixtureState());
      setLastMsgAt(Date.now());
      return;
    }
    let ws: WebSocket | null = null;
    let closed = false;
    let backoff = 1000;
    let reconnectTimer: number | undefined;
    let pollTimer: number | undefined;

    const fetchState = () =>
      api
        .state()
        .then((s) => {
          if (!closed && s) {
            setState(s);
            setLastMsgAt(Date.now());
          }
        })
        .catch(() => undefined);

    void fetchState();

    const connect = () => {
      if (closed) return;
      setConn('connecting');
      const url = `${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}/ws`;
      try {
        ws = new WebSocket(url);
      } catch {
        scheduleReconnect();
        return;
      }
      ws.onopen = () => {
        backoff = 1000;
        setConn('open');
        window.clearInterval(pollTimer);
        pollTimer = undefined;
        void fetchState();
      };
      ws.onmessage = (ev) => {
        try {
          handleMessage(JSON.parse(ev.data as string) as WsMessage);
        } catch {
          /* ignore malformed frame */
        }
      };
      ws.onclose = () => {
        setConn('closed');
        scheduleReconnect();
      };
      ws.onerror = () => {
        try {
          ws?.close();
        } catch {
          /* ignore */
        }
      };
    };

    const scheduleReconnect = () => {
      if (closed) return;
      if (pollTimer === undefined) pollTimer = window.setInterval(() => void fetchState(), 2000);
      window.clearTimeout(reconnectTimer);
      reconnectTimer = window.setTimeout(connect, backoff);
      backoff = Math.min(backoff * 2, 15000);
    };

    connect();
    return () => {
      closed = true;
      window.clearTimeout(reconnectTimer);
      window.clearInterval(pollTimer);
      try {
        ws?.close();
      } catch {
        /* ignore */
      }
    };
  }, [handleMessage]);

  return { state, conn, lastMsgAt, store: storeRef.current, signalEvents, exitEvents, tradeEvents };
}

/** Re-render every `ms` (for live countdowns / ages). Returns epoch seconds. */
export function useNow(ms = 1000): number {
  const [now, setNow] = useState(() => Date.now() / 1000);
  useEffect(() => {
    const id = window.setInterval(() => setNow(Date.now() / 1000), ms);
    return () => window.clearInterval(id);
  }, [ms]);
  return now;
}
