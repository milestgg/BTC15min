import tempfile

from backend.storage.parquet_recorder import RawEventRecorder, iter_raw_events

DAY = 1_797_033_600.0  # 2026-12-12 00:00:00 UTC


def test_record_flush_and_chronological_iteration():
    with tempfile.TemporaryDirectory() as d:
        r = RawEventRecorder(d, background=False)
        r.record("btc_trade", DAY + 1.0, {"ts": DAY + 1.0, "price": 1})
        r.record("kalshi_book", DAY + 1.5, {"ts": DAY + 1.5, "yes_bids": [[0.4, 1]]})
        r.record("btc_trade", DAY + 2.0, {"ts": DAY + 2.0, "price": 2})
        r.record("btc_book", DAY + 0.5, {"ts": DAY + 0.5, "bids": []})
        r.flush()
        r.record("btc_trade", DAY + 86400 + 1, {"ts": DAY + 86401, "price": 3})  # next date partition
        r.close()
        ev = list(iter_raw_events(d, None, None))
        assert [e[0] for e in ev] == sorted(e[0] for e in ev) and len(ev) == 5
        assert [e[1] for e in ev][:4] == ["btc_book", "btc_trade", "kalshi_book", "btc_trade"]
        assert ev[2][2]["yes_bids"] == [[0.4, 1]]
        sub = list(iter_raw_events(d, DAY + 1.0, DAY + 1.5))
        assert [e[0] for e in sub] == [DAY + 1.0, DAY + 1.5]
        assert [e[2]["price"] for e in iter_raw_events(d, DAY + 86400, None)] == [3]
        assert (r.root / "btc_trade" / "date=2026-12-12").exists() and (r.root / "btc_trade" / "date=2026-12-13").exists()


def test_auto_flush_on_row_threshold_and_empty_root():
    with tempfile.TemporaryDirectory() as d:
        assert list(iter_raw_events(d + "/nope", None, None)) == []
        r = RawEventRecorder(d, flush_rows=3, background=False)
        for i in range(3):
            r.record("btc_trade", DAY + i, {"ts": DAY + i})
        assert len(list(iter_raw_events(d))) == 3  # flushed without explicit flush()
        r.close()
