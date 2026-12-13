"""SQLite persistence (stdlib sqlite3, WAL, JSON blobs + indexed columns)."""

from __future__ import annotations

import json
import sqlite3
import threading
from dataclasses import asdict, fields
from pathlib import Path
from typing import Any, Optional, Type, TypeVar

from backend.core.models import ExitAlert, PaperTrade, Signal, to_jsonable

T = TypeVar("T")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS signals (
    id TEXT PRIMARY KEY, ts REAL NOT NULL, ticker TEXT NOT NULL, status TEXT, data TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_signals_ts ON signals(ts);
CREATE INDEX IF NOT EXISTS idx_signals_ticker ON signals(ticker, ts);
CREATE TABLE IF NOT EXISTS exit_alerts (
    rowid_ INTEGER PRIMARY KEY AUTOINCREMENT, signal_id TEXT NOT NULL, ts REAL NOT NULL, data TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_exit_alerts_ts ON exit_alerts(ts);
CREATE TABLE IF NOT EXISTS paper_trades (
    id TEXT PRIMARY KEY, signal_id TEXT, ticker TEXT, status TEXT, entry_ts REAL, ts REAL, data TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_paper_trades_ts ON paper_trades(ts);
CREATE TABLE IF NOT EXISTS config_overrides (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS no_trade_log (
    rowid_ INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, ticker TEXT, data TEXT NOT NULL
);
"""


def _from_dict(cls: Type[T], d: dict[str, Any]) -> T:
    names = {f.name for f in fields(cls)}  # type: ignore[arg-type]
    return cls(**{k: v for k, v in d.items() if k in names})  # type: ignore[call-arg]


def _dump(obj: Any) -> str:
    return json.dumps(to_jsonable(asdict(obj)), separators=(",", ":"))


class SqliteStore:
    def __init__(self, path: str) -> None:
        self.path = path
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.executescript(_SCHEMA)
            self._migrate()
            self._conn.commit()

    def _migrate(self) -> None:
        """Additive, idempotent schema upgrades (never drops or rewrites data)."""
        cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(paper_trades)").fetchall()}
        if "policy" not in cols:
            self._conn.execute("ALTER TABLE paper_trades ADD COLUMN policy TEXT NOT NULL DEFAULT 'default'")
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_paper_trades_policy ON paper_trades(policy, ts)")

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ------------------------------------------------------------------ signals
    def save_signal(self, s: Signal) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO signals(id, ts, ticker, status, data) VALUES (?,?,?,?,?)",
                (s.id, s.ts, s.ticker, s.status, _dump(s)),
            )
            self._conn.commit()

    def update_signal(self, s: Signal) -> None:
        self.save_signal(s)

    def get_signal(self, signal_id: str) -> Optional[Signal]:
        with self._lock:
            row = self._conn.execute("SELECT data FROM signals WHERE id=?", (signal_id,)).fetchone()
        return _from_dict(Signal, json.loads(row["data"])) if row else None

    def list_signals(self, limit: int = 200, ticker: Optional[str] = None) -> list[Signal]:
        q, args = "SELECT data FROM signals", []
        if ticker:
            q += " WHERE ticker=?"
            args.append(ticker)
        q += " ORDER BY ts DESC LIMIT ?"
        args.append(int(limit))
        with self._lock:
            rows = self._conn.execute(q, args).fetchall()
        return [_from_dict(Signal, json.loads(r["data"])) for r in rows]

    # ------------------------------------------------------------------ exit alerts
    def save_exit_alert(self, a: ExitAlert) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO exit_alerts(signal_id, ts, data) VALUES (?,?,?)", (a.signal_id, a.ts, _dump(a))
            )
            self._conn.commit()

    def list_exit_alerts(self, limit: int = 200) -> list[ExitAlert]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT data FROM exit_alerts ORDER BY ts DESC, rowid_ DESC LIMIT ?", (int(limit),)
            ).fetchall()
        return [_from_dict(ExitAlert, json.loads(r["data"])) for r in rows]

    # ------------------------------------------------------------------ paper trades
    def save_paper_trade(self, t: PaperTrade) -> None:
        """Upsert by id."""
        ts = t.entry_ts if t.entry_ts is not None else (t.exit_ts or 0.0)
        with self._lock:
            self._conn.execute(
                "INSERT INTO paper_trades(id, signal_id, ticker, status, entry_ts, ts, data, policy) VALUES (?,?,?,?,?,?,?,?) "
                "ON CONFLICT(id) DO UPDATE SET signal_id=excluded.signal_id, ticker=excluded.ticker, "
                "status=excluded.status, entry_ts=excluded.entry_ts, ts=excluded.ts, data=excluded.data, policy=excluded.policy",
                (t.id, t.signal_id, t.ticker, t.status, t.entry_ts, ts, _dump(t), t.policy),
            )
            self._conn.commit()

    def replace_signal_trades(self, signal: Signal, trades: list[PaperTrade]) -> None:
        """ONE transaction: update the signal row, delete the signal's paper trades and insert `trades` (all or nothing)."""
        with self._lock:
            try:
                self._conn.execute("BEGIN")
                self._conn.execute(
                    "INSERT OR REPLACE INTO signals(id, ts, ticker, status, data) VALUES (?,?,?,?,?)",
                    (signal.id, signal.ts, signal.ticker, signal.status, _dump(signal)),
                )
                self._conn.execute("DELETE FROM paper_trades WHERE signal_id=?", (signal.id,))
                for t in trades:
                    ts = t.entry_ts if t.entry_ts is not None else (t.exit_ts or 0.0)
                    self._conn.execute(
                        "INSERT INTO paper_trades(id, signal_id, ticker, status, entry_ts, ts, data, policy) VALUES (?,?,?,?,?,?,?,?)",
                        (t.id, t.signal_id, t.ticker, t.status, t.entry_ts, ts, _dump(t), t.policy),
                    )
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    def list_paper_trades(self, limit: Optional[int] = None, policy: Optional[str] = None) -> list[PaperTrade]:
        """Most recent first (by entry/exit time, then insertion); optionally one exit policy only."""
        q = "SELECT data, policy FROM paper_trades" + (" WHERE policy = ?" if policy else "") + " ORDER BY ts DESC, rowid DESC"
        args: list[Any] = [policy] if policy else []
        if limit is not None:
            q += " LIMIT ?"
            args.append(int(limit))
        with self._lock:
            rows = self._conn.execute(q, args).fetchall()
        out = []
        for r in rows:
            d = json.loads(r["data"])
            d.setdefault("policy", r["policy"])
            out.append(_from_dict(PaperTrade, d))
        return out

    # ------------------------------------------------------------------ config overrides
    def get_config_overrides(self) -> dict:
        with self._lock:
            row = self._conn.execute("SELECT value FROM config_overrides WHERE key='overrides'").fetchone()
        return json.loads(row["value"]) if row else {}

    def set_config_overrides(self, d: dict) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO config_overrides(key, value) VALUES ('overrides', ?)", (json.dumps(d),)
            )
            self._conn.commit()

    # ------------------------------------------------------------------ no-trade log (optional)
    def log_no_trade(self, ts: float, ticker: Optional[str], data: dict) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO no_trade_log(ts, ticker, data) VALUES (?,?,?)", (ts, ticker, json.dumps(to_jsonable(data)))
            )
            self._conn.commit()

    def list_no_trade(self, limit: int = 200) -> list[dict]:
        with self._lock:
            rows = self._conn.execute("SELECT ts, ticker, data FROM no_trade_log ORDER BY ts DESC LIMIT ?", (int(limit),)).fetchall()
        return [{"ts": r["ts"], "ticker": r["ticker"], **json.loads(r["data"])} for r in rows]
