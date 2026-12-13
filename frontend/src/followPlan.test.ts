// Run: npm test   (node --test with built-in TypeScript stripping; no extra dependencies)
import test from 'node:test';
import assert from 'node:assert/strict';
import { alertKeyFor, buildBuyPlan, deriveFollowMode, fmtClock, findSellEvent, BUY_BUFFER_CENTS, STALE_AFTER_S, ET_TZ, LOCAL_TZ } from './followPlan.ts';

const NOW = 1_797_123_000; // 2026-12-13 00:50 UTC
const sig = (o: Record<string, unknown> = {}) => ({
  id: 's1', ts: NOW - 5, ticker: 'KXBTC15M-26DEC122015-15', direction: 'UP', entry_ask: 0.06, strike: 47708.73, tau_s: 1505, // closes 01:15 UTC
  take_profit_bid: 0.096, stop_loss_bid: 0.034, status: 'active', ...o,
}) as never;
const state = (o: Record<string, unknown> = {}) => ({
  active_signals: [], recent_exit_alerts: [], paper: { open_trades: [] }, contracts: { UP: { quote: { bid: 0.08 } }, DOWN: { quote: { bid: 0.5 } } }, market: null, ...o,
}) as never;
const base = { exitEvents: [], tradeEvents: {}, signalEvents: [], now: NOW, dismissed: new Set<string>() };

test('buy plan: pay-at-most is ask + buffer constant, contracts fit the $5 budget', () => {
  const b = buildBuyPlan(sig(), NOW);
  assert.equal(BUY_BUFFER_CENTS, 2);
  assert.equal(b.maxPay, 0.08);
  assert.equal(b.skipAbove, 0.08);
  assert.equal(b.contracts, 62); // floor(5 / 0.08)
  assert.ok(b.contracts * b.maxPay <= 5);
  assert.equal(b.headline, 'BUY UP (YES)');
  assert.equal(b.stop, 0.034);
  assert.equal(b.stopDerived, false);
  assert.match(b.contractLine, /≥ \$47,708\.73 at 8:15 pm ET/);
  assert.equal(buildBuyPlan(sig({ direction: 'DOWN' }), NOW).headline, 'BUY DOWN (NO)');
});

test('buy plan: always has a hard stop below entry (derived when missing, never 100% loss)', () => {
  const b = buildBuyPlan(sig({ stop_loss_bid: null }), NOW);
  assert.equal(b.stopDerived, true);
  assert.ok(b.stop !== null && b.stop > 0 && b.stop < 0.06);
});

test('staleness after 20 s and no alert for stale signals', () => {
  assert.equal(buildBuyPlan(sig({ ts: NOW - STALE_AFTER_S }), NOW).stale, false);
  assert.equal(buildBuyPlan(sig({ ts: NOW - STALE_AFTER_S - 1 }), NOW).stale, true);
  const fresh = deriveFollowMode({ ...base, state: state({ active_signals: [sig()] }) });
  assert.equal(fresh.kind, 'buy');
  assert.equal(alertKeyFor(fresh, NOW), 'buy:s1');
  const stale = deriveFollowMode({ ...base, state: state({ active_signals: [sig({ ts: NOW - 60 })] }) });
  assert.equal(stale.kind, 'buy');
  assert.equal(alertKeyFor(stale, NOW), null);
});

test('clock formatting: UTC-6 and ET', () => {
  const close = 1_797_124_500; // 01:15 UTC
  assert.equal(fmtClock(close, LOCAL_TZ), '7:15 pm');
  assert.equal(fmtClock(close, ET_TZ), '8:15 pm');
});

test('wait when nothing is going on', () => {
  assert.equal(deriveFollowMode({ ...base, state: state() }).kind, 'wait');
});

test('holding once the paper position is open and the entry window passed; buy while fresh', () => {
  const trade = { id: 't1', signal_id: 's1', status: 'open', policy: 'full40', direction: 'UP', qty: 62, entry_price: 0.06, trailing: true, trail_bid: 0.081, peak_bid: 0.09, stop_loss_bid: 0.034, ticker: 'x' };
  const s = (age: number) => state({ active_signals: [sig({ ts: NOW - age })], paper: { open_trades: [trade] } });
  assert.equal(deriveFollowMode({ ...base, state: s(5) }).kind, 'buy');
  const m = deriveFollowMode({ ...base, state: s(40) });
  assert.equal(m.kind, 'holding');
  if (m.kind === 'holding') {
    assert.equal(m.hold.bid, 0.08);
    assert.ok(Math.abs((m.hold.pnlCents ?? 0) - 2) < 1e-9);
    assert.ok(Math.abs((m.hold.pnlPct ?? 0) - 1 / 3) < 1e-9);
    assert.equal(m.hold.trailing, true);
    assert.equal(m.hold.trailBid, 0.081);
    assert.ok(Math.abs((m.hold.toStopCents ?? 0) - 4.6) < 1e-9);
  }
});

test('sell now: from exit alert or closed trade, stays 60 s even if a new signal appears, dismissable, ignores settlement', () => {
  const alert = { signal_id: 's1', ts: NOW - 10, reason: 'stop_loss', detail: '', bid: 0.034 };
  let m = deriveFollowMode({ ...base, state: state({ recent_exit_alerts: [alert] }) });
  assert.equal(m.kind, 'sellnow');
  assert.equal(alertKeyFor(m, NOW), 'sell:s1');
  // new signal 5 s after the exit does not hide it before 60 s
  const newer = sig({ id: 's2', ts: NOW - 5 });
  m = deriveFollowMode({ ...base, state: state({ recent_exit_alerts: [alert], active_signals: [newer] }) });
  assert.equal(m.kind, 'sellnow');
  // after 60 s a newer signal takes over
  const old = { ...alert, ts: NOW - 70 };
  m = deriveFollowMode({ ...base, state: state({ recent_exit_alerts: [old], active_signals: [newer] }) });
  assert.equal(m.kind, 'buy');
  // dismissed
  m = deriveFollowMode({ ...base, state: state({ recent_exit_alerts: [alert] }), dismissed: new Set(['s1']) });
  assert.equal(m.kind, 'wait');
  // too old
  assert.equal(findSellEvent(state({ recent_exit_alerts: [{ ...alert, ts: NOW - 500 }] }), [], {}, NOW), null);
  // closed trade only (no alert); settlement is not a sell instruction
  const closed = { id: 't', signal_id: 's9', status: 'closed', policy: 'full40', exit_ts: NOW - 3, exit_reason: 'stop_loss', exit_price: 0.03 } as never;
  assert.equal(findSellEvent(state(), [], { t: closed }, NOW)?.bid, 0.03);
  const settled = { ...(closed as object), exit_reason: 'held_to_settlement' } as never;
  assert.equal(findSellEvent(state(), [], { t: settled }, NOW), null);
  // alert + trade close for the same signal collapse to one event
  assert.equal(findSellEvent(state({ recent_exit_alerts: [alert] }), [], { t: { ...(closed as object), signal_id: 's1' } as never }, NOW)?.signalId, 's1');
});
