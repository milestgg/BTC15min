"""Timestamp helpers shared by feeds."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Optional

_FRAC = re.compile(r"\.(\d+)")


def parse_rfc3339(s: Any) -> Optional[float]:
    """RFC3339 string (any fractional precision, 'Z' or offset) -> epoch seconds."""
    if s is None or s == "":
        return None
    if isinstance(s, (int, float)):
        return float(s)
    txt = str(s).strip()
    if txt.endswith(("Z", "z")):
        txt = txt[:-1] + "+00:00"
    txt = _FRAC.sub(lambda m: "." + (m.group(1) + "000000")[:6], txt, count=1)
    try:
        dt = datetime.fromisoformat(txt)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def fnum(x: Any, default: Optional[float] = None) -> Optional[float]:
    """Parse numeric strings like '0.0700' / None safely."""
    if x is None or x == "":
        return default
    try:
        return float(x)
    except (TypeError, ValueError):
        return default
