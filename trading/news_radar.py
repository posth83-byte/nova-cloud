"""Free, read-only crypto news sentiment radar.

Fetches public RSS feeds with short timeouts. It never submits or influences orders;
it produces explainable watch signals for the dashboard only.
"""
from __future__ import annotations

import re
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any

FEEDS = (
    ("CoinDesk", "https://www.coindesk.com/arc/outboundfeeds/rss/"),
    ("Cointelegraph", "https://cointelegraph.com/rss"),
)
ALIASES = {
    "BTC": ("bitcoin", "btc"),
    "XBT": ("bitcoin", "btc"),
    "ETH": ("ethereum", "ether", "eth"),
    "SOL": ("solana", "sol"),
    "XRP": ("ripple", "xrp"),
    "ADA": ("cardano", "ada"),
    "DOGE": ("dogecoin", "doge"),
    "AVAX": ("avalanche", "avax"),
    "DOT": ("polkadot", "dot"),
    "LINK": ("chainlink", "link"),
    "LTC": ("litecoin", "ltc"),
    "ALGO": ("algorand", "algo"),
    "ATOM": ("cosmos", "atom"),
    "NEAR": ("near protocol", "near"),
    "SUI": ("sui",),
    "TON": ("toncoin", "ton"),
    "UNI": ("uniswap", "uni"),
    "SHIB": ("shiba inu", "shib"),
    "BCH": ("bitcoin cash", "bch"),
    "ETC": ("ethereum classic", "etc"),
}
POSITIVE = (
    "approval", "approved", "partnership", "integration",
    "adoption", "launch", "launched", "upgrade", "mainnet", "listing",
    "investment", "funding", "surge", "rally", "record high",
    "bullish", "inflows", "etf", "acquisition", "expansion",
)
NEGATIVE = (
    "hack", "hacked", "exploit", "lawsuit", "sued", "ban",
    "banned", "investigation", "sec charges", "breach", "outage",
    "delisting", "insolvency", "bankruptcy", "fraud", "scam",
    "liquidation", "bearish", "outflows", "stolen",
)
MARKET_TERMS = ("crypto market", "bitcoin", "ethereum", "federal reserve", "interest rate", "sec", "etf", "regulation")


def _text(node: ET.Element, names: tuple[str, ...]) -> str:
    for child in list(node):
        tag = child.tag.rsplit("}", 1)[-1].lower()
        if tag in names:
            return " ".join(child.itertext()).strip()
    return ""


def _parse_date(raw: str) -> datetime | None:
    if not raw:
        return None
    try:
        value = parsedate_to_datetime(raw)
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    except (TypeError, ValueError, OverflowError):
        try:
            value = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            if value.tzinfo is None:
                value = value.replace(tzinfo=timezone.utc)
            return value.astimezone(timezone.utc)
        except (TypeError, ValueError):
            return None


def _read_feed(name: str, url: str) -> list[dict[str, Any]]:
    request = urllib.request.Request(
        url, headers={"User-Agent": "NOVA-Trade-News-Radar/1.0", "Accept": "application/rss+xml, application/atom+xml, application/xml"},
    )
    try:
        with urllib.request.urlopen(request, timeout=4) as response:
            payload = response.read(1_500_000)
        root = ET.fromstring(payload)
    except (urllib.error.URLError, TimeoutError, ET.ParseError, OSError):
        return []
    rows = []
    for node in root.iter():
        tag = node.tag.rsplit("}", 1)[-1].lower()
        if tag not in {"item", "entry"}:
            continue
        title = _text(node, ("title",))
        description = _text(node, ("description", "summary", "content"))
        link = _text(node, ("link",))
        if not link:
            for child in list(node):
                if child.tag.rsplit("}", 1)[-1].lower() == "link":
                    link = child.attrib.get("href", "")
                    if link:
                        break
        published = _parse_date(_text(node, ("pubdate", "published", "updated", "date")))
        if title:
            rows.append({
                "source": name, "title": re.sub(r"\s+", " ", title)[:300],
                "summary": re.sub(r"<[^>]+>", " ", description)[:500],
                "url": link, "published_at": published.isoformat() if published else None,
                "_published": published,
            })
        if len(rows) >= 60:
            break
    return rows


def build_news_radar(*, limit: int = 20) -> dict[str, Any]:
    """Return fresh, explainable headline sentiment. This is not a trade signal."""
    now = datetime.now(timezone.utc)
    fetched: list[dict[str, Any]] = []
    feed_status = []
    for name, url in FEEDS:
        rows = _read_feed(name, url)
        fetched.extend(rows)
        feed_status.append({"source": name, "items_received": len(rows), "status": "ok" if rows else "unavailable_or_empty"})
    seen: set[str] = set()
    ranked = []
    for item in fetched:
        key = re.sub(r"\W+", "", item["title"].lower())
        if not key or key in seen:
            continue
        seen.add(key)
        published = item.pop("_published", None)
        age_hours = ((now - published).total_seconds() / 3600) if published else None
        if age_hours is not None and (age_hours < -1 or age_hours > 72):
            continue
        text = (item["title"] + " " + item["summary"]).lower()
        positive_hits = [word.strip() for word in POSITIVE if word.strip() in text]
        negative_hits = [word.strip() for word in NEGATIVE if word.strip() in text]
        matched = []
        for symbol, aliases in ALIASES.items():
            if any(re.search(r"(?<![a-z0-9])" + re.escape(alias) + r"(?![a-z0-9])", text) for alias in aliases):
                matched.append(symbol)
        if not matched and any(term in text for term in MARKET_TERMS):
            matched = ["BTC", "ETH"]
        if not matched:
            continue
        sentiment = "positive" if len(positive_hits) > len(negative_hits) else "negative" if len(negative_hits) > len(positive_hits) else "mixed_or_unclear"
        # Missing publication time must never be treated as brand-new news.
        # Undated items remain visible, but receive lower freshness and confidence.
        freshness = (
            max(0.0, 1.0 - (age_hours / 72.0))
            if age_hours is not None else 0.25
        )
        directional_hits = len(positive_hits) + len(negative_hits)
        sentiment_confidence = (
            abs(len(positive_hits) - len(negative_hits)) / directional_hits
            if directional_hits else 0.0
        )
        time_confidence = 1.0 if age_hours is not None else 0.35
        confidence = round(min(1.0, sentiment_confidence * time_confidence), 3)
        strength = min(100, round(
            30 + 18 * abs(len(positive_hits) - len(negative_hits))
            + 10 * min(len(matched), 3) + 20 * freshness
            + 12 * confidence
        ))
        ranked.append({
            **item, "symbols": matched, "sentiment": sentiment,
            "positive_terms": positive_hits[:5], "negative_terms": negative_hits[:5],
            "age_hours": round(age_hours, 1) if age_hours is not None else None,
            "freshness_score": round(freshness, 3),
            "sentiment_confidence": confidence,
            "relevance_score": strength,
            "interpretation": "Possible positive catalyst; verify price/volume confirmation." if sentiment == "positive" else "Potential risk headline; review held exposure." if sentiment == "negative" else "No clear directional signal from headline alone.",
        })
    ranked.sort(key=lambda row: (-row["relevance_score"], row["age_hours"] if row["age_hours"] is not None else 9999))
    return {
        "mode": "read_only_news_intelligence",
        "execution_enabled": False, "orders_enabled": False,
        "generated_at": now.isoformat(), "lookback_hours": 72,
        "feeds": feed_status, "headline_count": len(ranked),
        "status": "available" if ranked else "no_fresh_matched_headlines",
        "method": "Free public RSS; ticker/entity matching, 72-hour freshness weighting, and explicit sentiment/time confidence. Not a price forecast.",
        "limitations": ["Headline sentiment can be wrong or incomplete.", "Ticker matches can be ambiguous.", "Undated headlines receive a low freshness/confidence score.", "News may already be priced in.", "News never overrides execution or risk controls."],
        "headlines": ranked[:max(1, min(limit, 50))],
    }
