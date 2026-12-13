from backend.core.config import LevelsCfg
from backend.core.models import BookSnapshot, Zone
from backend.indicators.levels import WallTracker, compute_zones, nearest_zones
from tests.analysis_helpers import T0, from_rows, make_book

ATR = 4.0  # cluster tol 1.0
CFG = LevelsCfg(timeframes=[60], round_number_steps=[], max_zones=10)


def _swing_high_rows(highs, gap=6):
    """Flat 990-1000 range with isolated spikes (swing highs) at the given prices."""
    rows = []
    base = (995.0, 997.0, 993.0, 996.0)
    for h in highs:
        rows += [base] * gap
        rows.append((996.0, h, 994.0, 995.0))
    rows += [base] * gap
    return rows


def _swing_low_rows(lows, gap=6):
    rows = []
    base = (995.0, 997.0, 993.0, 996.0)
    for l in lows:
        rows += [base] * gap
        rows.append((996.0, 997.0, l, 995.0))
    rows += [base] * gap
    return rows


def test_nearby_swings_cluster_into_one_zone_distant_stay_separate():
    rows = _swing_high_rows([1010.0, 1010.2, 1009.9, 1020.0]) 
    zs = compute_zones({60: from_rows(rows)}, None, None, 1000.0, T0 + 10_000, CFG, ATR)
    near = [z for z in zs if z.low <= 1010.0 <= z.high]
    assert len(near) == 1
    z = near[0]
    assert z.kind == "resistance" and z.touches >= 3
    assert "swing" in z.sources and "equal_levels" in z.sources
    far = [z for z in zs if z.low <= 1020.0 <= z.high]
    assert len(far) == 1 and far[0] is not z
    assert z.strength > far[0].strength  # more touches => stronger


def test_vwap_and_volume_nodes_never_produce_a_price_level():
    rows = _swing_high_rows([1010.0])
    vols = [5.0 if i % 7 == 0 else 1.0 for i in range(len(rows))]
    cs = from_rows(rows, vols=vols)
    base = compute_zones({60: cs}, None, None, 1000.0, T0 + 10_000, CFG, ATR)
    with_vwap = compute_zones({60: cs}, None, 1010.2, 1000.0, T0 + 10_000, CFG, ATR)  # a VWAP is passed but ignored
    assert [(z.low, z.high, z.sources) for z in base] == [(z.low, z.high, z.sources) for z in with_vwap]
    assert all("vwap" not in z.sources and "volume_node" not in z.sources for z in with_vwap)


def test_round_number_confluence_raises_strength():
    rows = _swing_high_rows([1010.0])
    base = compute_zones({60: from_rows(rows)}, None, None, 1000.0, T0 + 10_000, CFG, ATR)
    base_z = [z for z in base if z.low <= 1010 <= z.high][0]
    cfg = LevelsCfg(timeframes=[60], round_number_steps=[10.0], max_zones=20)
    rn = compute_zones({60: from_rows(rows)}, None, None, 1000.0, T0 + 10_000, cfg, ATR)
    z3 = [z for z in rn if z.low <= 1010 <= z.high][0]
    assert "round" in z3.sources and z3.strength > base_z.strength


def test_support_below_resistance_above_and_recency_decay():
    rows = _swing_low_rows([985.0]) + _swing_high_rows([1010.0])
    cs = from_rows(rows)
    now_fresh = cs[-1].start + 120
    zs = compute_zones({60: cs}, None, None, 1000.0, now_fresh, CFG, ATR)
    sup = [z for z in zs if z.low <= 985 <= z.high][0]
    res = [z for z in zs if z.low <= 1010 <= z.high][0]
    assert sup.kind == "support" and res.kind == "resistance"
    old = compute_zones({60: cs}, None, None, 1000.0, now_fresh + 10 * 3600, CFG, ATR)
    sup_old = [z for z in old if z.low <= 985 <= z.high][0]
    assert sup_old.strength < sup.strength


def test_book_walls_are_dropped_by_default_and_mapped_into_brti_space_on_request():
    book = make_book(mid=1000.0, n=60, tick=0.1, size=1.0, wall_at=10, wall_size=40.0)
    wall_price = book.bids[10][0]
    cs = from_rows(_swing_high_rows([1010.0]))
    off_cfg = LevelsCfg(timeframes=[60], round_number_steps=[], max_zones=10, book_wall_max_distance_bps=25.0)
    zs = compute_zones({60: cs}, book, None, 1000.0, 1000.0, off_cfg, ATR, wall_tracker=WallTracker(), wall_offset=-7.0)
    assert all("book_wall" not in z.sources for z in zs)  # default "off": Coinbase wall prices never become levels
    on_cfg = off_cfg.model_copy(update={"book_wall_mode": "mapped"})
    assert all("book_wall" not in z.sources for z in compute_zones({60: cs}, book, None, 1000.0, 1000.0, on_cfg, ATR))  # no live offset: dropped
    zm = compute_zones({60: cs}, book, None, 1000.0, 1000.0, on_cfg, ATR, wall_tracker=WallTracker(), wall_offset=-7.0)
    mapped = [z for z in zm if "book_wall" in z.sources]
    assert mapped and any(z.low <= wall_price - 7.0 <= z.high for z in mapped)  # moved by (official - Coinbase mid)
    assert not any(z.low <= wall_price <= z.high and "book_wall" in z.sources for z in zm)


def test_book_wall_persistence_increases_strength():
    book = make_book(mid=1000.0, n=60, tick=0.1, size=1.0, wall_at=10, wall_size=40.0)
    tracker = WallTracker()
    cfg = LevelsCfg(timeframes=[60], round_number_steps=[], max_zones=10, book_wall_max_distance_bps=25.0, book_wall_mode="mapped")
    cs = from_rows(_swing_high_rows([1010.0]))
    z0 = compute_zones({60: cs}, book, None, 1000.0, 1000.0, cfg, ATR, wall_tracker=tracker, wall_offset=0.0)
    wall_price = book.bids[10][0]
    zw0 = [z for z in z0 if z.low <= wall_price <= z.high]
    assert zw0 and "book_wall" in zw0[0].sources
    for t in range(1005, 1061, 5):  # wall stays visible on successive calls
        z1 = compute_zones({60: cs}, book, None, 1000.0, float(t), cfg, ATR, wall_tracker=tracker, wall_offset=0.0)
    zw1 = [z for z in z1 if z.low <= wall_price <= z.high][0]
    assert zw1.strength > zw0[0].strength
    # a wall that vanished and returns after a long gap restarts its persistence
    compute_zones({60: cs}, BookSnapshot(ts=0, bids=book.bids[:5], asks=book.asks[:5]), None, 1000.0, 1200.0, cfg, ATR, wall_tracker=tracker, wall_offset=0.0)
    z2 = compute_zones({60: cs}, book, None, 1000.0, 1300.0, cfg, ATR, wall_tracker=tracker, wall_offset=0.0)
    zw2 = [z for z in z2 if z.low <= wall_price <= z.high][0]
    assert zw2.strength < zw1.strength


def test_rejections_counted():
    # price repeatedly rejects 1005 from below
    rows = []
    for _ in range(4):
        rows += [(996, 997, 994, 996)] * 3 + [(996, 1005.2, 995, 998), (998, 998, 990, 991)]
    zs = compute_zones({60: from_rows(rows)}, None, None, 1000.0, T0 + 10_000, CFG, ATR)
    z = [z for z in zs if z.low <= 1005.2 <= z.high]
    assert z and "rejection" in z[0].sources and z[0].touches >= 3


def test_max_zones_and_side_balance():
    cfg = LevelsCfg(timeframes=[60], round_number_steps=[1.0], round_number_range_atr=6.0, max_zones=4)
    rows = _swing_low_rows([985.0]) + _swing_high_rows([1010.0])
    zs = compute_zones({60: from_rows(rows)}, None, None, 1000.0, T0 + 10_000, cfg, ATR)
    assert len(zs) == 4
    assert any(z.kind == "support" for z in zs) and any(z.kind == "resistance" for z in zs)
    assert all(0 <= z.strength <= 100 for z in zs)


def test_nearest_zones_for_price_and_strike():
    z = lambda lo, hi, s=50.0: Zone(kind="support", low=lo, high=hi, strength=s)
    zones = [z(98, 99), z(100, 101), z(104, 105), z(110, 111, 10.0)]
    sup, res = nearest_zones(zones, 102.0)
    assert (sup.low, res.low) == (100, 104)
    sup2, res2 = nearest_zones(zones, 106.0)  # strike far above
    assert (sup2.low, res2.low) == (104, 110)
    sup3, res3 = nearest_zones(zones, 106.0, min_strength=25)
    assert sup3.low == 104 and res3 is None
    assert nearest_zones([], 100.0) == (None, None)


def test_no_data_returns_empty():
    assert compute_zones({}, None, None, 1000.0, 0.0, CFG, ATR) == []
    assert compute_zones({60: from_rows(_swing_high_rows([1010.0]))}, None, None, 1000.0, 0.0, CFG, 0.0) == []
