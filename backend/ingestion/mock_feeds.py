"""SYNTHETIC market data for development and demos. Everything here is fake.

MockBtcFeed   - BTC ~ $100k with regime switching and engineered liquidity sweeps, aggressor trades, L2 book.
MockKalshiFeed - MOCK-KXBTC15M-* markets quoted around a local fair-value model, with deliberate mispricings.
All market tickers are prefixed "MOCK-", market.is_mock is True, FeedHealth.detail is "MOCK DATA".
"""

from __future__ import annotations

import asyncio
import collections
import logging
import math
import random
import time
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Optional

from backend.core.models import BookSnapshot, KalshiBook, KalshiMarket, KalshiTrade, Trade

if TYPE_CHECKING:
    from backend.ingestion.hub import MarketDataHub

log = logging.getLogger(__name__)

SECONDS_PER_YEAR = 365.25 * 86400


def _phi(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


# --------------------------------------------------------------------------- BTC model
class MockBtcModel:
    """Pure stepper (no I/O) so it can be pre-run quickly for history."""

    def __init__(self, start_ts: float, seed: Optional[int] = None, start_price: float = 100_000.0) -> None:
        self.rng = random.Random(seed)
        self.ts = start_ts
        self.mid = start_price * self.rng.uniform(0.99, 1.01)
        self.annual_vol = self.rng.uniform(0.5, 0.8)
        self.regime = "range"
        self.regime_until = start_ts + 90
        self.anchor = self.mid
        self.basis = 0.0
        self.trade_seq = 0
        self.hist: collections.deque[tuple[float, float]] = collections.deque()  # (ts, mid) @ ~1 Hz
        self.ref_hist: collections.deque[tuple[float, float]] = collections.deque()  # (ts, mid + basis) @ ~1 Hz
        self._last_hist_ts = 0.0
        self.sweep: Optional[dict] = None
        self.next_sweep_ts = start_ts + 75
        self.next_sweep_dir = self.rng.choice(["down", "up"])
        self.sweeps_done = 0
        self._aplus_pending = False
        self.last_flow = 0.0
        self.walls: dict[float, float] = {}

    # sigma per second (log) and absolute dollars
    @property
    def sigma_log_s(self) -> float:
        return self.annual_vol / math.sqrt(SECONDS_PER_YEAR)

    @property
    def sigma_abs_s(self) -> float:
        return self.sigma_log_s * self.mid

    @property
    def ref_price(self) -> float:
        """BRTI-like reference: Coinbase mid + slowly varying basis."""
        return self.mid + self.basis

    def _atr_proxy(self) -> float:
        return max(self.sigma_abs_s * math.sqrt(60.0) * 0.9, 5.0)

    def _recent_extreme(self, kind: str) -> Optional[float]:
        lo_ts, hi_ts = self.ts - 300.0, self.ts - 75.0  # old enough to be a confirmed swing on 15 s candles
        vals = [p for t, p in self.hist if lo_ts <= t <= hi_ts]
        if len(vals) < 20:
            return None
        return min(vals) if kind == "low" else max(vals)

    def _maybe_start_sweep(self) -> None:
        if self.sweep is not None or self.ts < self.next_sweep_ts:
            return
        d = self.next_sweep_dir
        ext = self._recent_extreme("low" if d == "down" else "high")
        if ext is None:
            self.next_sweep_ts = self.ts + 20
            return
        atr = self._atr_proxy()
        aplus = self._aplus_pending or self.rng.random() < 0.6
        # textbook sweeps penetrate ~0.3-0.5 of the analyzer's 60 s ATR (mock proxy ATR is ~0.55x of it)
        pen = (self.rng.uniform(0.6, 1.0) if aplus else self.rng.uniform(0.1, 0.4)) * atr
        target = ext - pen if d == "down" else ext + pen
        travel = (self.mid - target) if d == "down" else (target - self.mid)
        # make sure we actually have to travel through the level
        if travel <= 0:
            self.next_sweep_ts = self.ts + 15
            return
        # "textbook" capitulation-reversal setups: rally, steady sell-off into a swept swing low, absorption,
        # reclaim, displacement. Sweeps, order flow, structure shifts and stale Kalshi quotes then line up
        # occasionally in demo mode (a normal market would show this far less often).
        self._aplus_pending = False
        push_s = self.rng.uniform(70, 100) if aplus else self.rng.uniform(8, 16)
        setup_s = self.rng.uniform(40, 55)
        self.sweep = {
            "dir": d, "phase": "setup" if aplus else "push", "target": target, "level": ext, "atr": atr, "aplus": aplus,
            "push_s": push_s,
            "phase_end": self.ts + (setup_s if aplus else push_s),
            "reclaim_to": ext + (0.3 * atr if d == "down" else -0.3 * atr),
        }
        log.debug("mock sweep %s start level=%.1f target=%.1f aplus=%s", d, ext, target, aplus)

    def _finish_sweep(self, sw: dict) -> None:
        self.sweeps_done += 1
        self.sweep = None
        self.next_sweep_dir = "up" if sw["dir"] == "down" else self.rng.choice(["down", "up"])
        self.next_sweep_ts = self.ts + (self.rng.uniform(100, 200) if sw.get("aplus") else self.rng.uniform(150, 300))

    def _update_regime(self) -> None:
        if self.ts >= self.regime_until:
            self.regime = self.rng.choice(["trend_up", "trend_down", "range", "range"])
            self.regime_until = self.ts + self.rng.uniform(60, 240)
            self.anchor = self.mid
            self.annual_vol = min(0.8, max(0.5, self.annual_vol + self.rng.uniform(-0.08, 0.08)))

    def step(self, dt: float) -> list[Trade]:
        """Advance dt seconds; returns trades that occurred. Updates self.mid / self.last_flow."""
        rng = self.rng
        self.ts += dt
        self._update_regime()
        self._maybe_start_sweep()
        sigma = self.sigma_abs_s
        noise = rng.gauss(0.0, 1.0) * sigma * math.sqrt(dt)
        drift = 0.0
        buy_bias = 0.0
        size_mult = 1.0
        rate_mult = 1.0
        sw = self.sweep
        if sw is not None:
            remaining = max(sw["phase_end"] - self.ts, dt)
            ap = sw.get("aplus", False)
            sgn = -1.0 if sw["dir"] == "down" else 1.0  # direction of the stop run
            if sw["phase"] == "setup":  # rally away from the level (builds the distance for a steady sell-off)
                drift = -sgn * 1.0 * sw["atr"] / max(sw["phase_end"] - self.ts + 1.0, 5.0) * 0.5
                buy_bias = -0.12 * sgn
                if self.ts >= sw["phase_end"]:
                    sw["phase"] = "push"
                    sw["phase_end"] = self.ts + sw["push_s"]
            elif sw["phase"] == "push":
                drift = (sw["target"] - self.mid) / remaining
                noise *= 1.0 if ap else 0.4  # textbook sell-offs keep their pullbacks (lower highs) so a CHoCH can form
                buy_bias = 0.38 * sgn
                size_mult, rate_mult = (5.0, 2.5) if ap else (3.0, 2.0)
                if self.ts >= sw["phase_end"] or (
                    (sw["dir"] == "down" and self.mid <= sw["target"]) or (sw["dir"] == "up" and self.mid >= sw["target"])
                ):
                    sw["phase"] = "reclaim"
                    sw["phase_end"] = self.ts + (self.rng.uniform(4, 7) if ap else self.rng.uniform(5, 10))
            elif sw["phase"] == "reclaim":
                drift = (sw["reclaim_to"] - self.mid) / remaining
                noise *= 0.4
                buy_bias = -(0.55 if ap else 0.35) * sgn
                size_mult, rate_mult = (3.5, 2.5) if ap else (2.5, 1.8)
                reclaimed = (sw["dir"] == "down" and self.mid >= sw["level"] + 0.15 * sw["atr"]) or (
                    sw["dir"] == "up" and self.mid <= sw["level"] - 0.15 * sw["atr"]
                )
                if self.ts >= sw["phase_end"] or reclaimed:
                    if ap:
                        sw["phase"] = "absorb"
                        sw["phase_end"] = self.ts + self.rng.uniform(15, 25)
                    else:
                        self._finish_sweep(sw)
            elif sw["phase"] == "absorb":
                # just above the swept level: heavy aggressive flow in the old direction is absorbed (price holds)
                drift = (sw["reclaim_to"] - self.mid) * 0.3
                noise *= 0.25
                buy_bias = 0.35 * sgn
                size_mult, rate_mult = 3.5, 2.3
                if self.ts >= sw["phase_end"]:
                    sw["phase"] = "displace"
                    sw["t_start"] = self.ts
                    sw["phase_end"] = self.ts + self.rng.uniform(70, 100)
                    sw["dist"] = self.rng.uniform(2.5, 4.0) * sw["atr"]
            else:  # displace: impulsive move away from the level (creates FVG / CHoCH / EMA curl)
                total = max(sw["phase_end"] - sw["t_start"], 1.0)
                # impulsive legs with shallow pullbacks -> a visible trend (lower highs / higher lows, CHoCH then BOS)
                wave = 1.0 + 1.3 * math.sin(2.0 * math.pi * (self.ts - sw["t_start"]) / 36.0)
                drift = -sgn * sw["dist"] / total * wave
                noise *= 0.8
                buy_bias = -0.40 * sgn
                size_mult, rate_mult = 3.2, 2.3
                if self.ts >= sw["phase_end"]:
                    self._finish_sweep(sw)
        elif self.regime == "trend_up":
            drift, buy_bias = 0.08 * sigma, 0.08
        elif self.regime == "trend_down":
            drift, buy_bias = -0.08 * sigma, -0.08
        else:
            drift = (self.anchor - self.mid) * 0.02

        move = drift * dt + noise
        self.mid = max(1000.0, self.mid + move)
        # aggressive flow follows the move
        step_sd = max(sigma * math.sqrt(dt), 1e-9)
        flow = max(-1.0, min(1.0, move / (3 * step_sd)))
        self.last_flow = flow
        p_buy = min(0.95, max(0.05, 0.5 + buy_bias + 0.15 * flow))
        # basis OU (a few dollars)
        self.basis += (-0.05 * self.basis) * dt + rng.gauss(0, 0.8) * math.sqrt(dt)
        self.basis = max(-40.0, min(40.0, self.basis))

        # 1 Hz history
        if self.ts - self._last_hist_ts >= 1.0:
            self._last_hist_ts = self.ts
            self.hist.append((self.ts, self.mid))
            self.ref_hist.append((self.ts, self.mid + self.basis))
            cut = self.ts - 3700.0
            while self.hist and self.hist[0][0] < cut:
                self.hist.popleft()
            while self.ref_hist and self.ref_hist[0][0] < cut:
                self.ref_hist.popleft()

        # trades: 5-20 per second
        base_rate = 8.0 + 8.0 * abs(flow)
        lam = min(20.0, base_rate * rate_mult) * dt
        n = self._poisson(lam)
        trades: list[Trade] = []
        half = 0.5
        for k in range(n):
            side = "buy" if rng.random() < p_buy else "sell"
            size = min(5.0, rng.lognormvariate(math.log(0.012), 1.0) * size_mult)
            if rng.random() < 0.01:
                size = rng.uniform(0.4, 2.5) * size_mult
            px = self.mid + (half if side == "buy" else -half) + rng.uniform(-0.25, 0.25)
            self.trade_seq += 1
            trades.append(Trade(self.ts - dt + dt * (k + 1) / (n + 1), round(px, 2), round(size, 6), side, f"MOCK-{self.trade_seq}", "mock"))
        return trades

    def _poisson(self, lam: float) -> int:
        if lam <= 0:
            return 0
        if lam > 30:
            return max(0, int(self.rng.gauss(lam, math.sqrt(lam))))
        L, k, p = math.exp(-lam), 0, 1.0
        while True:
            p *= self.rng.random()
            if p <= L:
                return k
            k += 1

    def book(self, ts: float, depth: int = 50) -> BookSnapshot:
        rng = self.rng
        best_bid = math.floor(self.mid)
        best_ask = best_bid + (1 if rng.random() < 0.85 else 2)
        sw = self.sweep
        bid_mult = ask_mult = 1.0
        if sw is not None:
            if sw["phase"] == "push":
                if sw["dir"] == "down":
                    bid_mult = 0.55
                else:
                    ask_mult = 0.55
            else:
                if sw["dir"] == "down":
                    bid_mult = 1.9  # absorption: resting bids soak up selling
                else:
                    ask_mult = 1.9
        # persistent walls
        if rng.random() < 0.012:
            off = rng.randint(3, 45)
            px = float(best_bid - off if rng.random() < 0.5 else best_ask + off)
            self.walls[px] = rng.uniform(8.0, 40.0)
        for px in list(self.walls):
            if abs(px - self.mid) > 80 or rng.random() < 0.01:
                del self.walls[px]
        bids, asks = [], []
        for i in range(depth):
            bp, ap = float(best_bid - i), float(best_ask + i)
            grow = 1.0 + 0.04 * i
            bs = rng.lognormvariate(math.log(0.45 * grow), 0.7) * bid_mult
            as_ = rng.lognormvariate(math.log(0.45 * grow), 0.7) * ask_mult
            bids.append((bp, round(self.walls.get(bp, bs), 4)))
            asks.append((ap, round(self.walls.get(ap, as_), 4)))
        return BookSnapshot(ts, bids, asks, int(ts * 1000), True)


# --------------------------------------------------------------------------- BTC feed
class MockBtcFeed:
    def __init__(self, hub: "MarketDataHub", seed: Optional[int] = None, prefill_s: float = 1200.0, speed: float = 1.0) -> None:
        self.hub = hub
        self.prefill_s = prefill_s
        self.model = MockBtcModel(time.time() - prefill_s, seed)
        self.speed = speed
        hub.health["coinbase_l2"].detail = "MOCK DATA"
        hub.health["coinbase_trades"].detail = "MOCK DATA"

    def prefill(self) -> None:
        """Synthesize recent history straight into the candle aggregator so indicators work immediately."""
        m = self.model
        end = time.time()
        step = 0.25
        n_trades = 0
        while m.ts < end - step:
            for t in m.step(step):
                self.hub.candles.on_trade(t)
                self.hub.recent_trades.append(t)
                n_trades += 1
        horizon = m.ts - self.hub.settings.coinbase.recent_trades_window_s
        while self.hub.recent_trades and self.hub.recent_trades[0].ts < horizon:
            self.hub.recent_trades.popleft()
        if self.hub.recent_trades:
            self.hub.last_price = self.hub.recent_trades[-1].price
        log.info("mock prefill: %d synthetic trades (%.0fs of history)", n_trades, self.prefill_s)

    async def run(self) -> None:
        h = self.hub
        for name in ("coinbase_l2", "coinbase_trades"):
            h.health[name].connected = True
        m = self.model
        step = 0.1
        last_book = 0.0
        t_prev = time.time()
        m.ts = min(m.ts, t_prev)
        while True:
            await asyncio.sleep(step / self.speed)
            now = time.time()
            dt = min(max(now - m.ts, 0.0), 2.0)
            if dt <= 0:
                continue
            for t in m.step(dt):
                h.on_btc_trade(t, now, t.ts)
            if now - last_book >= 0.25:
                last_book = now
                h.on_btc_book(m.book(now), now, now)
            h.on_btc_ticker(math.floor(m.mid), math.floor(m.mid) + 1.0)


# --------------------------------------------------------------------------- Kalshi feed
def mock_tick(price: float) -> float:
    return 0.001 if (price < 0.10 or price > 0.90) else 0.01


def mock_price_ranges() -> list[dict[str, str]]:
    return [
        {"start": "0.0000", "end": "0.1000", "step": "0.001"},
        {"start": "0.1000", "end": "0.9000", "step": "0.01"},
        {"start": "0.9000", "end": "1.0000", "step": "0.001"},
    ]


def settlement_prob_up(ref: float, strike: float, tau: float, sigma_abs: float, observed: list[float], n: int = 60) -> float:
    """Local normal approximation of P(mean of the n one-second samples before close >= strike)."""
    m = len(observed)
    if tau > n:
        g = tau - n
        mean = ref
        var = sigma_abs**2 * (g + (n + 1) * (2 * n + 1) / (6.0 * n))
    else:
        m = min(m, n)
        k = n - m
        mean = (sum(observed[-m:] if m else []) + k * ref) / n
        var = sigma_abs**2 * k * (k + 1) * (2 * k + 1) / (6.0 * n * n)
    sd = math.sqrt(max(var, 1e-12))
    return 1.0 - _phi((strike - mean) / sd)


class MockKalshiFeed:
    def __init__(self, hub: "MarketDataHub", btc: MockBtcFeed, seed: Optional[int] = None) -> None:
        self.hub = hub
        self.btc = btc
        self.rng = random.Random(seed)
        self.market: Optional[KalshiMarket] = None
        self._noise = 0.0
        self._lag_until = 0.0
        self._lag_fair = 0.5
        self._pre_fair: Optional[float] = None
        self._shock_until = 0.0
        self._shock = 0.0
        self._seq = 0
        self._sizes: dict[tuple[str, float], float] = {}
        self._fair_hist: collections.deque[tuple[float, float, float]] = collections.deque()  # (ts, ref, fair)
        self._tid = 0
        self.note = ""
        for name in ("kalshi_market", "kalshi_book"):
            hub.health[name].detail = "MOCK DATA"

    # ------------------------------------------------------------------ market creation
    def _make_market(self, now: float) -> KalshiMarket:
        open_ts = math.floor(now / 900.0) * 900.0
        close_ts = open_ts + 900.0
        m = self.btc.model
        note = ""
        brti = self.hub.brti_mock
        strike = brti.avg60_at(int(open_ts) - 1) if brti is not None else None  # official-style: avg60 at open-1 s
        if strike is None:
            strike = m.ref_price
            note = " MOCK NOTE: started mid-window, strike = price at start."
        strike = round(strike, 2)
        dt = datetime.fromtimestamp(close_ts, tz=timezone.utc)
        suffix = dt.strftime("%y%b%d%H%M").upper()
        ticker = f"MOCK-KXBTC15M-{suffix}-{int(close_ts // 900) % 100:02d}"
        self.note = note
        return KalshiMarket(
            ticker=ticker,
            event_ticker=f"MOCK-KXBTC15M-{suffix}",
            series_ticker="MOCK-KXBTC15M",
            title=f"MOCK DATA - BTC price up in next 15 mins? (strike ${strike:,.2f})",
            open_ts=open_ts,
            close_ts=close_ts,
            expected_expiration_ts=close_ts + 60,
            strike=strike,
            strike_type="greater_or_equal",
            status="active",
            rules_primary="SYNTHETIC MOCK MARKET. YES iff mean of the 60 s MOCK BRTI before close >= strike (strike = mock BRTI 60 s average before open)." + note,
            rules_secondary="Mock data - not a real market.",
            price_ranges=mock_price_ranges(),
            fee_type="quadratic",
            fee_multiplier=1.0,
            settlement_window_s=60,
            is_mock=True,
        )

    # ------------------------------------------------------------------ quoting
    def _observed(self, mkt: KalshiMarket, now: float) -> list[float]:
        lo = mkt.close_ts - 60
        return [p for t, p in self.btc.model.ref_hist if lo <= t < now]

    def fair_value(self, mkt: KalshiMarket, now: float) -> float:
        m = self.btc.model
        return settlement_prob_up(m.ref_price, mkt.strike or m.ref_price, mkt.close_ts - now, m.sigma_abs_s, self._observed(mkt, now))

    def quoted_fair(self, mkt: KalshiMarket, now: float) -> float:
        rng = self.rng
        m = self.btc.model
        fair = self.fair_value(mkt, now)
        self._fair_hist.append((now, m.ref_price, fair))
        while self._fair_hist and self._fair_hist[0][0] < now - 4.0:
            self._fair_hist.popleft()
        # quotes lag after a fast BTC move
        if now >= self._lag_until and len(self._fair_hist) > 5:
            old_ts, old_ref, old_fair = self._fair_hist[0]
            if abs(m.ref_price - old_ref) > max(2.2 * m.sigma_abs_s * math.sqrt(max(now - old_ts, 1e-3)), 15.0) and rng.random() < 0.6:
                self._lag_until = now + rng.uniform(5, 20)
                self._lag_fair = old_fair
        # stale quotes after a textbook stop-run: market makers lag the reclaim for a few seconds, so the
        # contract on the reversal side is briefly cheap versus the settlement model (demo mode only)
        sw = m.sweep
        if sw is not None and sw.get("aplus"):
            if sw["phase"] in ("push", "reclaim", "absorb"):
                self._pre_fair = fair
            elif sw["phase"] == "displace" and not sw.get("lagged"):
                sw["lagged"] = True
                self._lag_until = now + rng.uniform(18, 32)
                self._lag_fair = self._pre_fair if self._pre_fair is not None else fair
        # random one-off shock mispricing
        if now >= self._shock_until and rng.random() < 0.004:
            self._shock_until = now + rng.uniform(6, 14)
            self._shock = rng.choice([-1, 1]) * rng.uniform(0.05, 0.12)
        base = self._lag_fair if now < self._lag_until else fair
        if now < self._shock_until:
            base += self._shock
        self._noise = 0.9 * self._noise + rng.gauss(0, 0.006)
        return min(0.985, max(0.015, base + self._noise))

    def _round_tick(self, p: float, up: bool) -> float:
        t = mock_tick(p)
        steps = math.ceil(p / t - 1e-9) if up else math.floor(p / t + 1e-9)
        return round(steps * t, 3)

    def _levels(self, side: str, best: float, n: int) -> list[tuple[float, float]]:
        out = []
        p = best
        for _ in range(n):
            if p < 0.001 - 1e-9 or p > 0.999 + 1e-9:
                break
            key = (side, round(p, 3))
            if key not in self._sizes or self.rng.random() < 0.25:
                self._sizes[key] = float(self.rng.randint(20, 500))
            out.append((round(p, 3), self._sizes[key]))
            # step down by the local tick (tick below p)
            t = mock_tick(p - 1e-9)
            p = round(p - t, 3)
        return out

    def build_book(self, mkt: KalshiMarket, now: float) -> KalshiBook:
        rng = self.rng
        q = self.quoted_fair(mkt, now)
        spread = rng.choice([0.01, 0.01, 0.02, 0.02, 0.03])
        yes_bid = self._round_tick(q - spread / 2, up=False)
        yes_ask = self._round_tick(q + spread / 2, up=True)
        if yes_ask <= yes_bid:
            yes_ask = round(yes_bid + mock_tick(yes_bid), 3)
        yes_bid = min(max(yes_bid, 0.001), 0.998)
        yes_ask = min(max(yes_ask, yes_bid + 0.001), 0.999)
        no_bid = round(1.0 - yes_ask, 3)
        n_lv = rng.randint(6, 10)
        if len(self._sizes) > 400:
            self._sizes.clear()
        self._seq += 1
        return KalshiBook(
            mkt.ticker, now, self._levels("yes", round(yes_bid, 3), n_lv), self._levels("no", no_bid, n_lv), self._seq, True
        )

    # ------------------------------------------------------------------ loop
    async def run(self) -> None:
        h = self.hub
        rng = self.rng
        last_trade = 0.0
        h.health["kalshi_book"].connected = True
        h.health["kalshi_market"].connected = True
        while True:
            await asyncio.sleep(rng.uniform(0.2, 0.3))
            now = time.time()
            if self.btc.model.hist.__len__() < 2:
                continue
            if self.market is None or now >= self.market.close_ts:
                self.market = self._make_market(now)
                h.set_market(self.market, now)
                self._lag_until = self._shock_until = 0.0
                self._sizes.clear()
                if self.note:
                    log.warning("mock market %s:%s", self.market.ticker, self.note)
            h.touch_market(now)
            book = self.build_book(self.market, now)
            h.on_kalshi_book(book, now, now)
            if now - last_trade > rng.uniform(1.5, 6.0):
                last_trade = now
                flow = self.btc.model.last_flow
                side = "yes" if rng.random() < 0.5 + 0.3 * flow else "no"
                yb = book.best_ask("UP") if side == "yes" else book.best_bid("UP")
                if yb is not None:
                    self._tid += 1
                    h.on_kalshi_trade(
                        KalshiTrade(now, self.market.ticker, float(yb), float(rng.randint(1, 60)), side, f"MOCK-KT-{self._tid}"), now
                    )
