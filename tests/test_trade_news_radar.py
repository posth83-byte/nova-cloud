from datetime import datetime, timezone
from email.utils import format_datetime
from unittest.mock import patch

from trading import news_radar


class FakeResponse:
    def __init__(self, payload):
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self, _limit):
        return self.payload


def test_news_radar_matches_coin_and_scores_positive_headline():
    published = format_datetime(datetime.now(timezone.utc))
    xml = f"""<?xml version="1.0"?>
    <rss><channel><item>
      <title>Solana SOL announces major partnership and adoption</title>
      <description>Network expansion and institutional adoption.</description>
      <link>https://example.test/solana</link>
      <pubDate>{published}</pubDate>
    </item></channel></rss>""".encode()

    with patch.object(news_radar.urllib.request, "urlopen", side_effect=lambda *_a, **_k: FakeResponse(xml)):
        result = news_radar.build_news_radar()

    assert result["execution_enabled"] is False
    assert result["orders_enabled"] is False
    assert result["headline_count"] == 1
    headline = result["headlines"][0]
    assert "SOL" in headline["symbols"]
    assert headline["sentiment"] == "positive"
    assert headline["url"] == "https://example.test/solana"


def test_news_radar_returns_safe_empty_result_when_feeds_fail():
    with patch.object(news_radar.urllib.request, "urlopen", side_effect=TimeoutError):
        result = news_radar.build_news_radar()

    assert result["status"] == "no_fresh_matched_headlines"
    assert result["headlines"] == []
    assert result["orders_enabled"] is False



def test_undated_headline_is_not_scored_as_fresh():
    xml = b"""<rss><channel><item>
      <title>Bitcoin BTC approved major ETF partnership</title>
      <description>Positive adoption catalyst.</description>
      <link>https://example.test/bitcoin</link>
    </item></channel></rss>"""

    with patch.object(news_radar.urllib.request, "urlopen", side_effect=lambda *_a, **_k: FakeResponse(xml)):
        result = news_radar.build_news_radar()

    headline = result["headlines"][0]
    assert headline["age_hours"] is None
    assert headline["freshness_score"] == 0.25
    assert headline["sentiment_confidence"] < 1.0
