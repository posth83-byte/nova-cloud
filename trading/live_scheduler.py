"""Cadence guard shared by GitHub Actions and the free in-process fallback."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any


def is_live_tick_due(
    last_tick_at: Any,
    *,
    now: datetime | None = None,
    min_interval_seconds: int = 330,
) -> bool:
    """Return whether the live worker has gone long enough without a tick."""
    if min_interval_seconds < 0:
        raise ValueError("min_interval_seconds must be non-negative")
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    if not last_tick_at:
        return True
    try:
        previous = datetime.fromisoformat(str(last_tick_at).replace("Z", "+00:00"))
        if previous.tzinfo is None:
            previous = previous.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError, OverflowError):
        return True
    age_seconds = (
        current.astimezone(timezone.utc) - previous.astimezone(timezone.utc)
    ).total_seconds()
    return age_seconds >= min_interval_seconds
