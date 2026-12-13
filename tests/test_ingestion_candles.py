from backend.core.models import Candle, Trade
from backend.ingestion.candles import CandleAggregator


def mk(fill=True):
    return CandleAggregator([1, 5, 15, 60, 300, 900], {1: 100, 5: 100, 15: 100, 60: 100, 300: 100, 900: 100}, fill)


def T(ts, px, sz=1.0, side="buy"):
    return Trade(ts, px, sz, side)


def test_alignment_and_ohlcv():
    a = mk()
    a.on_trade(T(1000.2, 100, 1, "buy"))
    a.on_trade(T(1000.7, 102, 2, "sell"))
    a.on_trade(T(1000.9, 99, 0.5, "buy"))
    c = a.forming(1)
    assert c.start == 1000 and c.open == 100 and c.high == 102 and c.low == 99 and c.close == 99
    assert c.volume == 3.5 and c.buy_volume == 1.5 and c.sell_volume == 2 and c.trades == 3
    assert a.forming(60).start == 960 and a.forming(900).start == 900 and a.forming(300).start == 900
    assert a.forming(5).start == 1000 and a.forming(15).start == 990


def test_bucket_close_and_get_order():
    a = mk()
    a.on_trade(T(1000.5, 100))
    a.on_trade(T(1001.5, 101))
    cs = a.get(1)
    assert [c.start for c in cs] == [1000, 1001]
    assert cs[0].closed and not cs[1].closed
    assert [c.start for c in a.get(1, include_forming=False)] == [1000]
    assert len(a.get(1, limit=1)) == 1


def test_gap_fill_on_trade():
    a = mk()
    a.on_trade(T(1000.5, 100))
    a.on_trade(T(1004.5, 105))
    cs = a.get(1)
    assert [c.start for c in cs] == [1000, 1001, 1002, 1003, 1004]
    for c in cs[1:4]:
        assert c.volume == 0 and c.open == c.high == c.low == c.close == 100 and c.closed
    assert cs[4].open == 105


def test_on_time_closes_and_fills_without_trades():
    a = mk()
    a.on_trade(T(1000.5, 100))
    a.on_time(1003.2)
    cs = a.get(1)
    assert [c.start for c in cs] == [1000, 1001, 1002, 1003]
    assert cs[2].closed and not cs[3].closed and cs[3].close == 100
    # first real trade into a flat placeholder resets OHLC
    a.on_trade(T(1003.6, 110))
    c = a.forming(1)
    assert c.open == 110 and c.low == 110 and c.trades == 1


def test_no_fill_when_disabled():
    a = mk(fill=False)
    a.on_trade(T(1000.5, 100))
    a.on_trade(T(1004.5, 105))
    assert [c.start for c in a.get(1)] == [1000, 1004]
    a.on_time(1010)
    assert a.forming(1) is None


def test_out_of_order_applies_to_history_or_drops():
    a = CandleAggregator([1], {1: 3}, True)
    for s in range(1000, 1004):
        a.on_trade(T(s + 0.5, 100 + s - 1000))
    # history holds 1001,1002 (maxlen 3 incl. 1000? closed deque maxlen=3 -> 1000..1002) forming 1003
    a.on_trade(T(1002.9, 150, 2, "sell"))
    c = [c for c in a.get(1) if c.start == 1002][0]
    assert c.high == 150 and c.sell_volume == 2 and a.late_applied == 1
    a.on_trade(T(900.0, 50))
    assert a.dropped_out_of_order == 1
    assert all(c.start >= 1000 for c in a.get(1))


def test_history_bounded():
    a = CandleAggregator([1], {1: 5}, True)
    for s in range(1000, 1020):
        a.on_trade(T(s + 0.1, 100))
    assert len(a.get(1, include_forming=False)) == 5


def test_backfill_merge():
    a = mk()
    bf = [Candle(s, 60, 1, 2, 0.5, 1.5, 3.0, 9, 9, 7, False) for s in range(600, 1200, 60)]
    a.load_backfill(60, bf)
    cs = a.get(60)
    assert len(cs) == 10 and all(c.closed and c.buy_volume == 0 and c.sell_volume == 0 for c in cs)
    # live trade in bucket 1200; backfill overlapping forming bucket must not overwrite
    a.on_trade(T(1230.0, 50))
    a.load_backfill(60, [Candle(1200, 60, 1, 1, 1, 1, 1.0), Candle(1140, 60, 7, 7, 7, 7, 1.0)])
    cs = a.get(60)
    assert [c.start for c in cs][-1] == 1200 and cs[-1].open == 50
    assert [c for c in cs if c.start == 1140][0].open == 1  # existing wins? backfill only fills when absent
