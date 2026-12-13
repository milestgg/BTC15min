"""Shared data contracts for BTC Edge Engine.

Every module communicates through these dataclasses. Conventions:
- All timestamps are UNIX epoch seconds as float (UTC).
- All Kalshi prices are dollars per contract as float in [0, 1] (e.g. 0.24 == 24 cents).
- BTC prices are USD floats.
- "UP" == Kalshi YES (settlement average >= strike); "DOWN" == Kalshi NO.
- Trade.side is the AGGRESSOR (taker) side. Coinbase reports the maker side, so
  ingestion must invert it.

Modules MAY add new optional fields (with defaults) to these classes. They must
not rename or remove existing fields. Use `to_jsonable()` for API output.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field, fields, is_dataclass
from enum import Enum
from typing import Any, Literal, Optional

Side = Literal["buy", "sell"]
Direction = Literal["UP", "DOWN"]
Bias = Literal["bullish", "bearish"]
SetupType = Literal["settlement_undervaluation", "reversal_opportunity", "combined", "none"]
PriceLevel = tuple[float, float]  # (price, size)


# --------------------------------------------------------------------------- #
# Raw market data
# --------------------------------------------------------------------------- #
@dataclass(slots=True)
class Trade:
    ts: float
    price: float
    size: float
    side: Side  # aggressor / taker side
    trade_id: str = ""
    source: str = "coinbase"


@dataclass(slots=True)
class Candle:
    start: int  # bucket start, epoch seconds, aligned to interval
    interval: int  # seconds: 1, 5, 15, 60, 300, 900
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0
    buy_volume: float = 0.0  # aggressive buy volume
    sell_volume: float = 0.0  # aggressive sell volume
    trades: int = 0
    closed: bool = False

    @property
    def delta(self) -> float:
        return self.buy_volume - self.sell_volume

    @property
    def end(self) -> int:
        return self.start + self.interval


@dataclass(slots=True)
class BookSnapshot:
    """BTC L2 order book snapshot. bids sorted desc by price, asks asc."""

    ts: float
    bids: list[PriceLevel]
    asks: list[PriceLevel]
    sequence: int = 0
    valid: bool = True

    @property
    def best_bid(self) -> Optional[float]:
        return self.bids[0][0] if self.bids else None

    @property
    def best_ask(self) -> Optional[float]:
        return self.asks[0][0] if self.asks else None

    @property
    def mid(self) -> Optional[float]:
        if self.bids and self.asks:
            return (self.bids[0][0] + self.asks[0][0]) / 2.0
        return None


@dataclass(slots=True)
class KalshiMarket:
    ticker: str
    event_ticker: str
    series_ticker: str
    title: str
    open_ts: float
    close_ts: float
    expected_expiration_ts: Optional[float]
    strike: Optional[float]  # floor_strike: 60s BRTI average before open
    strike_type: str  # e.g. "greater_or_equal"
    status: str
    rules_primary: str = ""
    rules_secondary: str = ""
    price_ranges: list[dict[str, str]] = field(default_factory=list)
    fee_type: str = "quadratic"
    fee_multiplier: float = 1.0
    settlement_window_s: int = 60
    is_mock: bool = False

    def tau(self, now: float) -> float:
        """Seconds remaining until close (>= 0)."""
        return max(0.0, self.close_ts - now)


@dataclass(slots=True)
class KalshiBook:
    """Kalshi order book. Kalshi only publishes bids for each side.

    yes_bids / no_bids: (price, contracts) sorted by price DESC (best first).
    A NO bid at p is equivalent to a YES ask at 1 - p, and vice versa.
    """

    ticker: str
    ts: float
    yes_bids: list[PriceLevel]
    no_bids: list[PriceLevel]
    seq: int = 0
    valid: bool = True

    def bids(self, direction: Direction) -> list[PriceLevel]:
        return self.yes_bids if direction == "UP" else self.no_bids

    def asks(self, direction: Direction) -> list[PriceLevel]:
        """Executable asks for `direction`, sorted ascending (best first)."""
        opposite = self.no_bids if direction == "UP" else self.yes_bids
        return [(round(1.0 - p, 4), s) for p, s in opposite]

    def best_bid(self, direction: Direction) -> Optional[float]:
        b = self.bids(direction)
        return b[0][0] if b else None

    def best_ask(self, direction: Direction) -> Optional[float]:
        a = self.asks(direction)
        return a[0][0] if a else None


@dataclass(slots=True)
class KalshiTrade:
    ts: float
    ticker: str
    yes_price: float
    count: float
    taker_outcome_side: Literal["yes", "no"]
    trade_id: str = ""


@dataclass(slots=True)
class FeedHealth:
    name: str
    connected: bool = False
    last_msg_ts: Optional[float] = None
    latency_ms: Optional[float] = None  # local receive time - exchange event time
    stale: bool = True
    reconnects: int = 0
    gaps: int = 0  # detected sequence gaps
    detail: str = ""


# --------------------------------------------------------------------------- #
# Analysis outputs
# --------------------------------------------------------------------------- #
@dataclass(slots=True)
class IndicatorState:
    timeframe: int
    rsi: Optional[float] = None
    vwap: Optional[float] = None
    atr: Optional[float] = None
    ema9: Optional[float] = None
    ema21: Optional[float] = None
    realized_vol_annual: Optional[float] = None  # annualized, decimal (0.45 == 45%)
    volume_z: Optional[float] = None


@dataclass(slots=True)
class Zone:
    kind: Literal["support", "resistance"]
    low: float
    high: float
    strength: float  # 0-100
    touches: int = 0
    sources: list[str] = field(default_factory=list)  # e.g. ["swing", "vwap", "round", "book_wall"]
    timeframe: int = 60
    last_touch_ts: Optional[float] = None

    @property
    def mid(self) -> float:
        return (self.low + self.high) / 2.0


@dataclass(slots=True)
class LiquidityLevel:
    price: float
    side: Literal["buy_side", "sell_side"]  # buy_side = above highs, sell_side = below lows
    kind: str  # swing_high, swing_low, equal_highs, equal_lows, prev_5m_high, prev_15m_low, cluster...
    strength: float  # 0-100
    timeframe: int
    ts: float  # when the level was formed
    swept: bool = False
    swept_ts: Optional[float] = None  # start of the first candle that traded beyond the level
    touches: int = 1  # number of swing points merged into this level (>=2 for equal highs/lows)


@dataclass(slots=True)
class Sweep:
    ts: float  # time the sweep was detected / last updated
    direction: Bias  # bullish = swept sell-side lows and reclaimed
    level_price: float
    level_kind: str
    extreme_price: float  # deepest price beyond the level
    timeframe: int
    status: Literal["pending", "confirmed", "failed"]  # failed == turned into a breakout
    quality: float  # 0-100
    components: dict[str, float] = field(default_factory=dict)  # magnitude, reclaim_speed, wick_ratio, rel_volume, orderflow, level_strength (each 0-1)
    reclaim_s: Optional[float] = None
    level_touches: int = 1


@dataclass(slots=True)
class FVG:
    id: str
    direction: Bias
    timeframe: int
    top: float
    bottom: float
    created_ts: float  # start time of the 3rd candle
    size: float
    age_bars: int
    fill_pct: float  # 0-100
    active: bool
    invalidated: bool
    distance: float  # signed: mid - current price


@dataclass(slots=True)
class SwingPoint:
    ts: float  # candle start time of the swing
    price: float
    kind: Literal["high", "low"]
    label: str  # "HH", "HL", "LH", "LL" or "" for the first
    timeframe: int
    confirmed_ts: float  # earliest time the swing was knowable (no look-ahead)


@dataclass(slots=True)
class StructureEvent:
    ts: float
    kind: Literal["BOS", "CHoCH"]
    direction: Bias
    price: float
    timeframe: int


@dataclass(slots=True)
class StructureState:
    timeframe: int
    trend: Literal["bullish", "bearish", "range"]
    swings: list[SwingPoint] = field(default_factory=list)
    events: list[StructureEvent] = field(default_factory=list)
    failed_breakouts: list[dict[str, Any]] = field(default_factory=list)


@dataclass(slots=True)
class OrderFlowState:
    obi: Optional[float] = None  # (bid - ask) / (bid + ask), within configured depth/distance
    cvd: float = 0.0  # cumulative volume delta over cvd window (BTC)
    cvd_slope: float = 0.0  # BTC per minute, recent
    aggressive_buy_vol: float = 0.0
    aggressive_sell_vol: float = 0.0
    rel_volume: Optional[float] = None  # recent volume / baseline
    volume_z: Optional[float] = None
    volume_spike: bool = False
    buy_pressure: float = 0.5  # 0..1 share of aggressive buy volume
    bid_walls: list[PriceLevel] = field(default_factory=list)
    ask_walls: list[PriceLevel] = field(default_factory=list)
    replenishment: dict[str, float] = field(default_factory=dict)  # {"bid": x, "ask": y}
    absorption: Optional[Bias] = None  # bullish = heavy selling absorbed (price held)
    divergence: Optional[Bias] = None  # bullish = price lower low, CVD higher low
    notes: list[str] = field(default_factory=list)
    # --- added by analysis module (optional) ---
    cvd_slope_prev: float = 0.0  # slope over the window before the recent one (BTC/min)
    aggressive_buy_vol_prev: float = 0.0
    aggressive_sell_vol_prev: float = 0.0
    book_top: dict[str, list[PriceLevel]] = field(default_factory=dict)  # state carried to the next call (replenishment)


@dataclass(slots=True)
class FactorContribution:
    factor: str  # sweep, sr, structure, orderflow, volume_absorption, fvg, momentum
    points: float
    max_points: float
    enabled: bool = True
    reasons: list[str] = field(default_factory=list)


@dataclass(slots=True)
class Penalty:
    name: str
    points: float
    reason: str


@dataclass(slots=True)
class ReversalScore:
    direction: Bias
    score: float  # final 0-100 after caps and penalties
    raw_score: float  # before penalties
    classification: str  # Weak / Developing / Moderate / Strong / Very strong
    factors: list[FactorContribution] = field(default_factory=list)
    penalties: list[Penalty] = field(default_factory=list)
    thesis: str = ""


@dataclass(slots=True)
class AnalysisSnapshot:
    ts: float
    price: float
    regime: str  # e.g. "trending_up", "trending_down", "range", "volatile"
    indicators: dict[int, IndicatorState] = field(default_factory=dict)
    zones: list[Zone] = field(default_factory=list)
    liquidity_levels: list[LiquidityLevel] = field(default_factory=list)
    sweeps: list[Sweep] = field(default_factory=list)
    fvgs: list[FVG] = field(default_factory=list)
    structure: dict[int, StructureState] = field(default_factory=dict)
    orderflow: OrderFlowState = field(default_factory=OrderFlowState)
    bullish: Optional[ReversalScore] = None
    bearish: Optional[ReversalScore] = None
    nearest_support: Optional[Zone] = None
    nearest_resistance: Optional[Zone] = None
    # Candidate BTC targets above / below current price: [{"price": p, "source": "fvg|zone|liquidity", "label": str}]
    targets_up: list[dict[str, Any]] = field(default_factory=list)
    targets_down: list[dict[str, Any]] = field(default_factory=list)
    # Nearest zones relative to the Kalshi strike (only when a strike is supplied)
    nearest_support_to_strike: Optional[Zone] = None
    nearest_resistance_to_strike: Optional[Zone] = None


# --------------------------------------------------------------------------- #
# Pricing / scanning / paper trading
# --------------------------------------------------------------------------- #
@dataclass(slots=True)
class FairValue:
    ts: float
    ref_price: float  # estimated BRTI-equivalent reference price (proxy + basis)
    strike: float
    tau_s: float
    sigma_per_sec: float  # log-return vol per sqrt(second)
    p_up: float  # base probability
    p_up_low: float  # range across volatility assumptions (min)
    p_up_high: float  # (max)
    up_value: float  # == p_up
    down_value: float  # == 1 - p_up
    delta_up_per_100: float  # change in p_up per +$100 BTC
    theta_up_per_min: float  # change in p_up per minute elapsed, price unchanged
    mean_settlement: float
    sd_settlement: float
    in_averaging_window: bool
    observed_samples: int
    basis: float
    basis_known: bool


@dataclass(slots=True)
class ContractQuote:
    direction: Direction
    ts: float
    bid: Optional[float]
    ask: Optional[float]
    bid_size: float = 0.0
    ask_size: float = 0.0
    spread: Optional[float] = None
    ask_depth: float = 0.0  # contracts available within N ticks of best ask
    bid_depth: float = 0.0


@dataclass(slots=True)
class ExecutionEstimate:
    direction: Direction
    side: Literal["buy", "sell"]
    quantity: float
    filled_qty: float
    avg_price: Optional[float]
    worst_price: Optional[float]
    fee: float
    fully_filled: bool


@dataclass(slots=True)
class ProjectionPoint:
    horizon_s: int
    btc_price: float
    tau_s: float
    fair_value_up: float
    fair_value_down: float
    exit_bid_up: float  # conservative executable bid estimate
    exit_bid_down: float


@dataclass(slots=True)
class Projection:
    direction: Direction
    btc_target: Optional[float]
    target_source: str
    btc_invalidation: Optional[float]
    points: list[ProjectionPoint] = field(default_factory=list)
    invalidation_value: Optional[float] = None  # theoretical contract value at invalidation
    invalidation_bid: Optional[float] = None  # conservative exit bid at invalidation


@dataclass(slots=True)
class ContractEvaluation:
    direction: Direction
    quote: ContractQuote
    fair_value: Optional[float]
    fair_value_low: Optional[float]
    fair_value_high: Optional[float]
    undervaluation: Optional[float]  # fair_value - ask
    reversal_score: float
    opportunity_score: float  # 0-100 heuristic, NOT a probability
    components: dict[str, float] = field(default_factory=dict)  # normalized 0-1 per component
    setup_type: SetupType = "none"
    btc_target: Optional[float] = None
    target_source: str = ""
    btc_invalidation: Optional[float] = None
    projected_exit_bid: Optional[float] = None
    take_profit_bid: Optional[float] = None  # lowest tick price giving take_profit_pct net profit after fees
    stop_loss_bid: Optional[float] = None  # highest tick price at which the net loss after fees reaches stop_loss_pct
    effective_exit_bid: Optional[float] = None  # min(projected_exit_bid, take_profit_bid): drives upside / RR
    undervaluation_pct: Optional[float] = None  # undervaluation / ask
    net_upside_pct: Optional[float] = None  # net_upside / (entry avg + entry fee per contract)
    invalidation_bid: Optional[float] = None
    est_fees: float = 0.0  # round-trip fees per contract
    net_upside: Optional[float] = None  # per contract after fees/slippage
    downside: Optional[float] = None  # per contract incl fees
    risk_reward: Optional[float] = None
    qualifies: bool = False
    failed_gates: list[str] = field(default_factory=list)
    explanation: list[str] = field(default_factory=list)
    quantity: float = 0.0  # contracts the sizing rule picks for this side (what every $/contract figure above assumes)
    budget: Optional[float] = None  # dollar budget (dollars mode) else None
    stake: Optional[float] = None  # estimated entry cost incl. fee for `quantity`


@dataclass(slots=True)
class Signal:
    id: str
    ts: float
    ticker: str
    direction: Direction
    setup_type: SetupType
    btc_price: float
    strike: float
    tau_s: float
    entry_ask: float
    fair_value: float
    undervaluation: float
    bull_score: float
    bear_score: float
    reversal_score: float
    opportunity_score: float
    btc_target: Optional[float]
    btc_invalidation: Optional[float]
    projected_exit_bid: Optional[float]
    invalidation_bid: Optional[float]
    net_profit_est: Optional[float]
    downside_est: Optional[float]
    risk_reward: Optional[float]
    max_hold_s: float
    explanation: list[str] = field(default_factory=list)
    status: Literal["active", "exited", "expired"] = "active"
    exit_reason: Optional[str] = None
    exit_ts: Optional[float] = None
    config_hash: str = ""
    # BRTI-terms copies (btc_price/btc_target/btc_invalidation above are in Coinbase "proxy" space and drive
    # the exit logic); the dashboard shows these: brti = proxy + basis at signal time.
    basis: float = 0.0
    btc_price_brti: Optional[float] = None
    btc_target_brti: Optional[float] = None
    btc_invalidation_brti: Optional[float] = None
    take_profit_bid: Optional[float] = None
    take_profit_pct: Optional[float] = None
    stop_loss_bid: Optional[float] = None
    stop_loss_pct: Optional[float] = None
    no_bid_since: Optional[float] = None  # runtime: first time with no bid (drives the no-bid stop); not meaningful to clients
    effective_exit_bid: Optional[float] = None
    undervaluation_pct: Optional[float] = None
    net_upside_pct: Optional[float] = None
    # Hold-to-settlement state (exits.hold_*): True while the model is confident this contract finishes in the money.
    hold_active: bool = False
    hold_since: Optional[float] = None
    hold_confidence: Optional[float] = None  # latest confidence (band-low or centre) for this side
    # Sizing at signal time (scanner estimate): contracts that fit the budget, and the dollar budget (None in contracts mode)
    quantity: float = 0.0
    budget: Optional[float] = None
    stake: Optional[float] = None  # estimated entry cost incl. fee for `quantity`
    # "Working" state (exits.soft_exits_only_when_not_working): btc_target_hit_ts latches the first time the official BRTI
    # reached btc_target; working is the latest evaluation; max_hold_extended = the one-time extension was applied.
    btc_target_hit_ts: Optional[float] = None
    working: bool = False
    max_hold_extended: bool = False
    of_flip_since: Optional[float] = None  # runtime: first time the order-flow flip condition held continuously (exits.orderflow_flip_persist_s)


@dataclass(slots=True)
class ExitAlert:
    signal_id: str
    ts: float
    reason: str  # stop_loss, take_profit, target_bid, btc_target, invalidation, reversal_decay, orderflow_flip, edge_lost, max_hold, expiry
    detail: str
    bid: Optional[float] = None


@dataclass(slots=True)
class PaperTrade:
    id: str
    signal_id: str
    ticker: str
    direction: Direction
    setup_type: SetupType
    opportunity_score: float
    qty: float
    status: Literal["pending", "open", "closed", "not_filled"] = "pending"
    entry_ts: Optional[float] = None
    entry_price: Optional[float] = None  # avg fill incl slippage
    entry_fee: float = 0.0
    exit_ts: Optional[float] = None
    exit_price: Optional[float] = None
    exit_fee: float = 0.0
    pnl: Optional[float] = None  # total $ after fees
    exit_reason: Optional[str] = None
    mfe: float = 0.0  # max favorable excursion per contract (bid - entry)
    mae: float = 0.0  # max adverse excursion per contract (negative)
    hold_s: Optional[float] = None
    note: str = ""
    policy: str = "default"  # exit-rule name (paper.exit_policies); "default" = legacy single-rule trades
    peak_gain_pct: Optional[float] = None  # highest net-of-fees gain (fraction of entry cost) seen while open
    stop_loss_bid: Optional[float] = None  # this trade's own hard stop (from its entry fill)
    exits: list = field(default_factory=list)  # partial/final sell fills: {ts, qty, avg_price, fee, reason}
    # Hold-to-settlement: held_to_settle is True while the trade is in HOLD mode (and stays True if it settles in HOLD);
    # it is reset to False if HOLD mode ends before settlement (hold_exited_ts set). hold_entered_ts is kept.
    held_to_settle: bool = False
    hold_entered_ts: Optional[float] = None
    hold_confidence_at_entry: Optional[float] = None
    hold_confidence: Optional[float] = None  # latest confidence while open
    hold_exited_ts: Optional[float] = None
    # Working state: working_latched_ts = btc_target was reached since entry (stays set); working = latest evaluation (latched
    # or net >= 0 after fees at the best bid); breakeven_stop_bid = armed breakeven stop level on the remaining qty.
    working_latched_ts: Optional[float] = None
    working: bool = False
    breakeven_stop_bid: Optional[float] = None
    # Trailing take-profit: trailing = armed at the policy TP and still riding; peak_bid = highest best bid since entry;
    # trail_bid = current sell trigger (bid <= trail_bid for trail_confirm_s); trail_floor_bid = never sell below this (arm TP).
    trailing: bool = False
    trailing_armed_ts: Optional[float] = None
    peak_bid: Optional[float] = None
    trail_bid: Optional[float] = None
    trail_floor_bid: Optional[float] = None


# --------------------------------------------------------------------------- #
# JSON helper
# --------------------------------------------------------------------------- #
def to_jsonable(obj: Any) -> Any:
    """Convert dataclasses / tuples / enums / NaN to plain JSON-safe structures.

    Dataclass @property values are not included; dict keys are stringified.
    NaN and inf floats become None.
    """
    if obj is None or isinstance(obj, (str, bool, int)):
        return obj
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, Enum):
        return obj.value
    if is_dataclass(obj) and not isinstance(obj, type):
        out = {f.name: to_jsonable(getattr(obj, f.name)) for f in fields(obj)}
        if isinstance(obj, Zone):
            out["mid"] = obj.mid
        return out
    if isinstance(obj, dict):
        return {str(k): to_jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set)):
        return [to_jsonable(v) for v in obj]
    try:  # numpy scalars
        import numpy as np

        if isinstance(obj, np.generic):
            return to_jsonable(obj.item())
        if isinstance(obj, np.ndarray):
            return to_jsonable(obj.tolist())
    except ImportError:  # pragma: no cover
        pass
    return str(obj)
