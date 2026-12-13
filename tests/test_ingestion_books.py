from backend.ingestion.orderbook import KalshiOrderBook, L2OrderBook


def test_l2_snapshot_update_remove_sorted():
    b = L2OrderBook()
    b.apply_snapshot([(100, 1), (99, 2), (98, 3)], [(101, 1), (102, 2), (103, 3)], 1.0)
    b.apply_update("bid", 99.5, 4, 2.0)
    b.apply_update("ask", 102, 0, 2.0)
    b.apply_update("bid", 98, 0.0, 2.0)
    s = b.snapshot(2)
    assert s.bids == [(100.0, 1.0), (99.5, 4.0)]
    assert s.asks == [(101.0, 1.0), (103.0, 3.0)]
    assert s.valid and s.best_bid == 100 and s.best_ask == 101 and s.mid == 100.5
    assert 98.0 not in b.bids and 102.0 not in b.asks


def test_l2_crossed_marks_invalid_until_snapshot():
    b = L2OrderBook()
    b.apply_snapshot([(100, 1)], [(101, 1)], 1.0)
    b.apply_update("bid", 101.5, 1, 2.0)
    assert not b.valid and not b.snapshot(5).valid
    b.apply_snapshot([(100, 1)], [(101, 1)], 3.0)
    assert b.valid


def test_kalshi_snapshot_desc_and_to_book():
    k = KalshiOrderBook()
    k.apply_snapshot("T", [(0.01, 5), (0.07, 10), (0.05, 3)], [(0.20, 4), (0.90, 1)], 7, 1.0)
    bk = k.to_book()
    assert bk.yes_bids == [(0.07, 10), (0.05, 3), (0.01, 5)]
    assert bk.no_bids == [(0.90, 1), (0.20, 4)]
    assert bk.best_ask("UP") == 0.1 and bk.best_bid("UP") == 0.07 and bk.valid and bk.seq == 7


def test_kalshi_delta_and_gap():
    k = KalshiOrderBook()
    k.apply_snapshot("T", [(0.5, 10)], [(0.4, 10)], 1, 1.0)
    assert k.apply_delta("yes", 0.5, -4, 2, 2.0)
    assert k.apply_delta("yes", 0.51, 6, 3, 2.0)
    assert k.apply_delta("yes", 0.5, -6, 4, 2.0)  # removes level
    bk = k.to_book()
    assert bk.yes_bids == [(0.51, 6)] and bk.seq == 4
    assert not k.apply_delta("no", 0.4, 1, 6, 3.0)  # gap
    assert not k.valid and not k.to_book().valid
    k.apply_snapshot("T", [(0.5, 1)], [], 10, 4.0)
    assert k.valid and k.apply_delta("no", 0.3, 2, 11, 5.0)


def test_kalshi_delta_without_snapshot_rejected():
    k = KalshiOrderBook()
    assert not k.apply_delta("yes", 0.5, 1, 1, 1.0)
