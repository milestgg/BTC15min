let ctx: AudioContext | null = null;

export function beep(kind: 'signal' | 'exit' = 'signal'): void {
  try {
    const AC = window.AudioContext || (window as unknown as { webkitAudioContext: typeof AudioContext }).webkitAudioContext;
    if (!AC) return;
    ctx = ctx ?? new AC();
    if (ctx.state === 'suspended') void ctx.resume();
    const t0 = ctx.currentTime;
    const notes = kind === 'signal' ? [880, 1175] : [660, 440];
    notes.forEach((f, i) => {
      const o = ctx!.createOscillator();
      const g = ctx!.createGain();
      o.type = 'sine';
      o.frequency.value = f;
      g.gain.setValueAtTime(0.0001, t0 + i * 0.18);
      g.gain.exponentialRampToValueAtTime(0.15, t0 + i * 0.18 + 0.02);
      g.gain.exponentialRampToValueAtTime(0.0001, t0 + i * 0.18 + 0.16);
      o.connect(g).connect(ctx!.destination);
      o.start(t0 + i * 0.18);
      o.stop(t0 + i * 0.18 + 0.18);
    });
  } catch {
    /* audio unavailable */
  }
}

export function notifySupported(): boolean {
  return typeof Notification !== 'undefined';
}

export function notifyPermission(): NotificationPermission | 'unsupported' {
  return notifySupported() ? Notification.permission : 'unsupported';
}

export async function requestNotifyPermission(): Promise<NotificationPermission | 'unsupported'> {
  if (!notifySupported()) return 'unsupported';
  try {
    return await Notification.requestPermission();
  } catch {
    return Notification.permission;
  }
}

export function desktopNotify(title: string, body: string): void {
  try {
    if (notifySupported() && Notification.permission === 'granted') new Notification(title, { body });
  } catch {
    /* ignore */
  }
}

function tones(seq: { f: number; at: number; dur: number; type: OscillatorType; gain: number }[]): void {
  try {
    const AC = window.AudioContext || (window as unknown as { webkitAudioContext: typeof AudioContext }).webkitAudioContext;
    if (!AC) return;
    ctx = ctx ?? new AC();
    if (ctx.state === 'suspended') void ctx.resume();
    const t0 = ctx.currentTime;
    for (const n of seq) {
      const o = ctx.createOscillator();
      const g = ctx.createGain();
      o.type = n.type;
      o.frequency.value = n.f;
      g.gain.setValueAtTime(0.0001, t0 + n.at);
      g.gain.exponentialRampToValueAtTime(n.gain, t0 + n.at + 0.015);
      g.gain.exponentialRampToValueAtTime(0.0001, t0 + n.at + n.dur);
      o.connect(g).connect(ctx.destination);
      o.start(t0 + n.at);
      o.stop(t0 + n.at + n.dur + 0.02);
    }
  } catch {
    /* audio unavailable */
  }
}

/** BUY: three quick rising sine notes (friendly "go"). */
export function beepBuy(): void {
  tones([660, 880, 1175].map((f, i) => ({ f, at: i * 0.13, dur: 0.11, type: 'sine' as const, gain: 0.2 })));
}

/** SELL NOW: urgent low/high square alarm, three times (clearly different from BUY). */
export function beepSell(): void {
  const seq: { f: number; at: number; dur: number; type: OscillatorType; gain: number }[] = [];
  for (let r = 0; r < 3; r++) {
    seq.push({ f: 960, at: r * 0.5, dur: 0.2, type: 'square', gain: 0.16 });
    seq.push({ f: 480, at: r * 0.5 + 0.22, dur: 0.2, type: 'square', gain: 0.16 });
  }
  tones(seq);
}

const SEEN_KEY = 'btc.follow.seen';
const memSeen = new Set<string>();

/** Returns true the first time a key is seen in this browser tab session (persisted in sessionStorage), false afterwards. */
export function claimOnce(key: string): boolean {
  try {
    const arr: string[] = JSON.parse(sessionStorage.getItem(SEEN_KEY) ?? '[]');
    if (arr.includes(key)) return false;
    arr.push(key);
    sessionStorage.setItem(SEEN_KEY, JSON.stringify(arr.slice(-300)));
    return true;
  } catch {
    if (memSeen.has(key)) return false;
    memSeen.add(key);
    return true;
  }
}
