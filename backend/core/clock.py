"""Clock abstraction. Only ingestion and the engine loop read time, via a Clock."""

from __future__ import annotations

import time
from typing import Protocol, runtime_checkable


@runtime_checkable
class Clock(Protocol):
    def now(self) -> float:  # epoch seconds
        ...


class WallClock:
    """Real wall-clock time."""

    def now(self) -> float:
        return time.time()


class SimClock:
    """Simulated clock for historical replay; time only moves when told to."""

    def __init__(self, start: float = 0.0) -> None:
        self._t = float(start)

    def now(self) -> float:
        return self._t

    def set(self, ts: float) -> None:
        self._t = float(ts)

    def advance(self, dt: float) -> float:
        self._t += float(dt)
        return self._t
