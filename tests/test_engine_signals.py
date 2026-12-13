import pytest

from backend.opportunity_scanner.entry_gates import NEUTRAL_OVERRIDES
from tests.engine_helpers import build_engine, make_tmpdir, refresh_feeds, rm

OPEN_GATES = {
    "scanner": {
        "min_reversal_score": 0.0, "min_opportunity_score": 0.0, "min_undervaluation": -1.0, "min_net_upside": -1.0,
        "min_risk_reward": -1000.0, "max_spread": 1.0, "min_time_remaining_s": 0.0, "min_entry_price": 0.0,
        "max_entry_price": 1.0, "signal_cooldown_s": 90.0,
        **NEUTRAL_OVERRIDES,  # the shipped entry-timing gates (settings.yaml) are open too
    },
    "paper": {"execution_delay_ms": 0},
}


@pytest.fixture
def tmp():
    d = make_tmpdir()
    yield d
    rm(d)


def test_duplicate_signals_prevented_end_to_end(tmp):
    eng, hub, clock, mkt, px = build_engine(tmp, strike_delta=15.0, **OPEN_GATES)
    emitted = []
    for i in range(12):
        now = clock.now() + 1.0
        clock.set(now)
        refresh_feeds(hub, now, px)
        ctx = eng.tick(now, raise_errors=True)
        assert ctx.data_ok, ctx.reasons
        emitted += ctx.scan.new_signals
    assert emitted, "relaxed gates should let a signal through"
    keys = [(s.ticker, s.direction) for s in emitted]
    assert len(keys) == len(set(keys)), "no duplicate signal for the same market + direction (active / cooldown)"
    assert len(emitted) <= 2
    # one paper trade per signal AND exit policy, entered at an executable ask
    trades = eng.paper.all_trades()
    assert len(trades) == len(emitted) * len(eng.settings.paper.exit_policies)
    assert all(t.signal_id in {s.id for s in emitted} for t in trades)
    assert any(t.status in ("open", "pending") for t in trades)
    assert eng.signals_total == len(emitted)
    # state lists them as active
    assert len(eng.state()["active_signals"]) == len(eng.scanner.active_signals())


def test_signals_persist_and_update(tmp):
    from backend.storage.sqlite_store import SqliteStore

    eng, hub, clock, mkt, px = build_engine(tmp, strike_delta=15.0, **OPEN_GATES)
    eng.store = SqliteStore(f"{tmp}/p.sqlite")
    for _ in range(3):
        now = clock.now() + 1.0
        clock.set(now)
        refresh_feeds(hub, now, px)
        eng.tick(now, raise_errors=True)
    assert eng.store.list_signals()
    assert eng.list_signals(10)[0]["ticker"] == mkt.ticker
    assert eng.store.list_paper_trades()
    eng.store.close()
    eng.store = None


def test_apply_config_validates_and_applies(tmp):
    from backend.api.engine import ConfigError

    eng, hub, clock, mkt, px = build_engine(tmp)
    h0 = eng._config_hash
    out = eng.apply_config({"scanner": {"min_reversal_score": 55.0}})
    assert out["scanner"]["min_reversal_score"] == 55.0
    assert eng.scanner.settings.scanner.min_reversal_score == 55.0
    assert eng.analyzer.settings is eng.settings and eng._config_hash != h0
    with pytest.raises(ConfigError):
        eng.apply_config({"scanner": {"min_reversal_score": "abc"}})
    with pytest.raises(ConfigError) as ei:
        eng.apply_config({"nope": 1})
    assert ei.value.errors[0]["loc"] == ["nope"]
    assert eng.settings.scanner.min_reversal_score == 55.0  # invalid input left config untouched
