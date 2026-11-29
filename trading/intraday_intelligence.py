"""Small, testable bridge between read-only news and live trade ranking."""
from __future__ import annotations

from typing import Any


def build_news_symbol_map(headlines: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """Index matched headlines by base ticker; ignore malformed entries."""
    result: dict[str, list[dict[str, Any]]] = {}
    for headline in headlines:
        if not isinstance(headline, dict):
            continue
        symbols = headline.get("symbols") or []
        if not isinstance(symbols, list):
            continue
        for raw_symbol in symbols:
            symbol = str(raw_symbol or "").strip().upper()
            if symbol:
                result.setdefault(symbol, []).append(headline)
    return result


def _fresh(headline: dict[str, Any], max_age_hours: float = 12.0) -> bool:
    try:
        age = float(headline.get("age_hours"))
    except (TypeError, ValueError):
        return False
    return 0 <= age <= max_age_hours


def has_fresh_negative_news(headlines: list[dict[str, Any]]) -> bool:
    """Only a fresh, explicitly negative matched headline vetoes a new buy."""
    return any(
        str(item.get("sentiment") or "").lower() == "negative" and _fresh(item)
        for item in headlines if isinstance(item, dict)
    )


def news_priority_adjustment(headlines: list[dict[str, Any]]) -> float:
    """Bounded watchlist ranking adjustment; headlines never generate orders."""
    fresh = [item for item in headlines if isinstance(item, dict) and _fresh(item)]
    positive = sum(str(item.get("sentiment") or "").lower() == "positive" for item in fresh)
    negative = sum(str(item.get("sentiment") or "").lower() == "negative" for item in fresh)
    return max(-12.0, min(8.0, positive * 4.0 - negative * 8.0))
