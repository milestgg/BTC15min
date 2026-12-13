// Translates backend jargon (no-trade gate strings, exit reasons, signal explanations) into plain English
// for the Simple view. Unknown strings fall back to the raw text (minus the "UP:/DOWN:" prefix).

const stripSide = (s: string) => s.replace(/^\s*(UP|DOWN)\s*:\s*/i, '').trim();

/** Rank so the most "blocking" reasons come first when we only show one sentence. */
interface Rule {
  re: RegExp;
  text: (m: RegExpMatchArray) => string;
  rank: number;
}

const RULES: Rule[] = [
  { re: /time remaining\s+[\d.]+s\s*>\s*max/i, text: () => 'Too early in this market — waiting for the later part of the window', rank: 4 },
  { re: /order flow against/i, text: () => "Order flow isn't backing this side yet", rank: 3 },
  { re: /contract falling/i, text: () => "Contract price is still falling — waiting for it to turn", rank: 3 },
  { re: /BTC not confirming/i, text: () => "BTC isn't moving in this direction yet", rank: 3 },
  { re: /reversal not confirmed/i, text: () => 'Reversal not confirmed yet (no structure break, price still at the low/high)', rank: 3 },
  { re: /edge not robust/i, text: () => 'Looks cheap only under some volatility assumptions', rank: 3 },
  { re: /stop too close/i, text: () => 'Stop level too close — normal noise could stop the trade out', rank: 4 },
  {
    re: /time remaining\s+(-?[\d.]+)s\s*<\s*min\s+([\d.]+)s/i,
    text: (m) => `Too little time left in this market (needs ${Math.max(1, Math.round(Number(m[2]) / 60))}+ min)`,
    rank: 0,
  },
  { re: /time remaining/i, text: () => 'Too little time left in this market', rank: 0 },
  { re: /data not OK|fair value unavailable|no executable ask/i, text: () => 'Waiting for reliable data', rank: 1 },
  { re: /reversal score/i, text: () => 'No confirmed BTC reversal yet', rank: 2 },
  {
    re: /^(?:undervalued|overvalued by).*<\s*min\s+([\d.]+)¢\s+or\s+([\d.]+)%/i,
    text: (m) => `Contract isn't cheap enough (needs ${m[1]}¢ or ${m[2]}% below fair value)`,
    rank: 3,
  },
  { re: /^(undervalu|overvalued)/i, text: () => "Contract isn't cheap enough", rank: 3 },
  { re: /risk\/reward/i, text: () => 'Potential reward is too small compared with the risk', rank: 4 },
  {
    re: /net upside.*<\s*min\s+[\d.]+¢\s+or\s+\+?([\d.]+)%/i,
    text: (m) => `Not enough profit potential (needs +${m[1]}% after fees)`,
    rank: 5,
  },
  { re: /net upside/i, text: () => 'Expected profit is too small', rank: 5 },
  { re: /^spread/i, text: () => 'Spread is too wide', rank: 6 },
  { re: /entry ask/i, text: () => 'Price too close to 0¢ or 100¢', rank: 7 },
  { re: /ask depth/i, text: () => 'Not enough contracts available', rank: 8 },
  { re: /no BTC target/i, text: () => 'No clear price target for BTC yet', rank: 9 },
  { re: /cooldown/i, text: () => 'Short pause after the last signal', rank: 10 },
  { re: /already open/i, text: () => 'A signal on this side is already open', rank: 10 },
  { re: /opportunity score/i, text: () => 'Overall setup score is too low', rank: 11 },
];

export function plainReason(raw: string): { text: string; rank: number } {
  const s = stripSide(raw);
  for (const r of RULES) {
    const m = s.match(r.re);
    if (m) return { text: r.text(m), rank: r.rank };
  }
  return { text: s, rank: 99 };
}

/** Friendly, de-duplicated reasons. Backend order (most limiting first) is kept, except that "no time left" and
 *  "no data" always come first because nothing else matters then. */
export function plainReasons(raw: string[] | null | undefined, max = 3): string[] {
  const out: { text: string; rank: number; i: number }[] = [];
  (raw ?? []).forEach((r, i) => {
    if (typeof r !== 'string' || !r.trim()) return;
    const p = plainReason(r);
    if (!out.some((o) => o.text === p.text)) out.push({ ...p, i });
  });
  out.sort((a, b) => (a.rank <= 1 || b.rank <= 1 ? a.rank - b.rank : 0) || a.i - b.i);
  return out.slice(0, max).map((o) => o.text);
}

export const EXIT_REASON_TEXT: Record<string, string> = {
  take_profit: 'Take-profit reached (+40% after fees)',
  take_profit_trim: 'Sold half at the first profit target',
  take_profit_runner: 'Sold the rest at the second profit target',
  stop_loss: 'Stop-loss hit (capped loss at −50%)',
  trailing_take_profit: 'Sold after pulling back from its peak (locked in most of the gain)',
  breakeven_stop: 'Fell back to breakeven after hitting target — sold flat',
  expiry_settlement: 'Held to settlement',
  settled_no_exit: 'Could not sell before close — settled',
  target_bid: 'Profit target reached',
  btc_target: 'BTC hit its target',
  invalidation: 'Setup failed — BTC broke the stop level',
  reversal_decay: 'Reversal is fading',
  orderflow_flip: 'Buying/selling pressure turned against you',
  edge_lost: 'Contract is no longer cheap — take profit',
  max_hold: 'Max hold time reached',
  expiry: 'Market is about to close',
  held_to_settlement: 'Held to settlement',
  hold_start: 'Holding to settlement',
  hold_end: 'No longer holding to settlement',
};

/** "Holding to settlement: 93% chance to finish in the money" (hold_start event text). */
/** Trim policies still sell their first slice at its profit target; only the rest is held. */
export const HOLD_REST_TEXT = 'Holding the rest to settlement';

export function plainHoldStart(conf: number | null | undefined): string {
  return typeof conf === 'number' && Number.isFinite(conf)
    ? `Holding to settlement: ${Math.round(conf * 100)}% chance to finish in the money`
    : 'Holding to settlement: very likely to finish in the money';
}

/** hold_end event text: the model is no longer confident, so the normal exit rules apply again. */
export function plainHoldEnd(conf?: number | null): string {
  return typeof conf === 'number' && Number.isFinite(conf)
    ? `No longer holding: only ${Math.round(conf * 100)}% chance to finish in the money — normal exit rules apply`
    : 'No longer holding to settlement — normal exit rules apply';
}

/** exit_reason held_to_settlement: say how it finished. */
export function plainHeldResult(won: boolean | null | undefined): string {
  if (won === true) return 'Held to settlement — finished in the money';
  if (won === false) return 'Held to settlement — finished out of the money';
  return 'Held to settlement';
}

/** Plain label for an exit-rule name: full40 -> "Sell all at +40%", trim40_run80 -> "Sell half at +40%, rest at +80% (breakeven stop)". */
export function policyLabel(name: string | null | undefined): string {
  if (!name || name === 'default') return 'Original rule';
  let m = name.match(/^full(\d+)$/);
  if (m) return `Sell all at +${m[1]}%`;
  m = name.match(/^trim(\d+)_run(\d+)$/);
  if (m) return `Sell half at +${m[1]}%, rest at +${m[2]}% (breakeven stop)`;
  return name;
}

export function plainExitReason(reason: string | null | undefined, tpPct?: number | null, detail?: string | null, stopPct?: number | null, won?: boolean | null): string {
  if (!reason) return 'Time to exit';
  if (reason === 'held_to_settlement') return plainHeldResult(won);
  if (reason === 'stop_loss') {
    if (typeof detail === 'string' && /no bids/i.test(detail)) return 'Stop-loss: nobody is bidding — sell now to cap the loss';
    if (typeof stopPct === 'number') return `Stop-loss hit (capped loss at −${Math.round(stopPct * 100)}%)`;
  }
  if (reason === 'take_profit' && typeof tpPct === 'number') return `Take-profit reached (+${Math.round(tpPct * 100)}% after fees)`;
  return EXIT_REASON_TEXT[reason] ?? reason.replace(/_/g, ' ');
}

/** Good exits (take the win) vs. bad ones (cut the loss) drive the card colour. */
export function exitIsProfit(reason: string | null | undefined): boolean {
  return reason === 'take_profit' || reason === 'take_profit_trim' || reason === 'take_profit_runner' || reason === 'target_bid' || reason === 'btc_target' || reason === 'edge_lost';
}

const JARGON: [RegExp, string][] = [
  [/\bBRTI\b/g, 'BTC index'],
  [/\bOBI\b/g, 'order-book pressure'],
  [/\bCVD\b/g, 'buy/sell pressure'],
  [/\bFVG\b/g, 'price gap'],
  [/\bCHoCH\b/g, 'trend change'],
  [/\bBOS\b/g, 'breakout'],
  [/\bsweep(s|ed)?\b/gi, 'stop-run'],
  [/\babsorption\b/gi, 'absorbed selling'],
  [/\bliquidity\b/gi, 'resting orders'],
  [/\bbasis\b/gi, 'offset'],
];

function shorten(s: string, max = 78): string {
  const t = s.trim();
  if (t.length <= max) return t;
  const cut = t.slice(0, max);
  const sp = cut.lastIndexOf(' ');
  return (sp > 40 ? cut.slice(0, sp) : cut).replace(/[,;:\s]+$/, '') + '…';
}

/** Turn the backend's explanation lines into up to 3 short, readable ones. */
export function plainExplanations(lines: string[] | null | undefined, max = 3): string[] {
  const out: string[] = [];
  for (const raw of lines ?? []) {
    if (typeof raw !== 'string') continue;
    let s = raw.trim();
    const m = s.match(/^\w+ \(\d+\/\d+\):\s*(.*)$/); // "sweep (21/25): text"
    if (m) s = m[1];
    s = s.replace(/\s*\((?:band|strength|score)[^)]*\)/gi, '');
    for (const [re, to] of JARGON) s = s.replace(re, to);
    s = s.charAt(0).toUpperCase() + s.slice(1);
    out.push(shorten(s));
    if (out.length >= max) break;
  }
  return out;
}
