"""Read-only news context for Trade AI dashboard opportunities.

News is explanatory metadata only; it must never change ranking or execution.
"""
from __future__ import annotations

from typing import Any


def enrich_opportunities_with_news(
    candidates: list[dict[str, Any]], news: dict[str, Any]
) -> list[dict[str, Any]]:
    headlines = news.get("headlines") or []
    enriched: list[dict[str, Any]] = []
    for candidate in candidates:
        symbol = str(candidate.get("symbol") or "").upper().split("/", 1)[0]
        if symbol == "XBT":
            symbol = "BTC"
        relevant = []
        for row in headlines:
            symbols = {str(item).upper() for item in (row.get("symbols") or [])}
            if symbol in symbols or (symbol == "BTC" and "XBT" in symbols):
                relevant.append(row)

        positive = 0.0
        negative = 0.0
        sources: set[str] = set()
        for row in relevant:
            age = row.get("age_hours")
            try:
                # Undated stories receive deliberately low weight, never "fresh" weight.
                freshness = (
                    max(0.0, min(1.0, 1.0 - float(age) / 72.0))
                    if age is not None else 0.25
                )
            except (TypeError, ValueError):
                freshness = 0.25
            weight = freshness * (1.0 if row.get("source") else 0.75)
            sentiment = row.get("sentiment")
            if sentiment == "positive":
                positive += weight
            elif sentiment == "negative":
                negative += weight
            if row.get("source"):
                sources.add(str(row["source"]))

        net = positive - negative
        if not relevant:
            label = "no_recent_news"
        elif abs(net) <= 0.25:
            label = "mixed_or_unclear"
        elif net > 0:
            label = "positive_context"
        else:
            label = "negative_context"

        confidence = min(100, round(abs(net) * 35 + min(len(sources), 2) * 10))
        enriched.append({
            **candidate,
            "news_context": {
                "label": label,
                "confidence": confidence,
                "headline_count": len(relevant),
                "source_count": len(sources),
                "sources": sorted(sources),
                "positive_weight": round(positive, 2),
                "negative_weight": round(negative, 2),
                "affects_market_score": False,
                "affects_orders": False,
            },
        })
    return enriched
