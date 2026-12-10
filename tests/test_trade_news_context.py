from trading.news_context import enrich_opportunities_with_news


def test_news_context_is_read_only_and_preserves_market_score():
    candidates = [{"symbol": "SOL/EUR", "score": 72.5, "buy_signal": False}]
    news = {"headlines": [
        {"symbols": ["SOL"], "sentiment": "positive", "age_hours": 2, "source": "CoinDesk"},
        {"symbols": ["SOL"], "sentiment": "positive", "age_hours": 8, "source": "Cointelegraph"},
    ]}
    result = enrich_opportunities_with_news(candidates, news)
    assert result[0]["score"] == 72.5
    assert result[0]["buy_signal"] is False
    assert result[0]["news_context"]["label"] == "positive_context"
    assert result[0]["news_context"]["source_count"] == 2
    assert result[0]["news_context"]["affects_market_score"] is False
    assert result[0]["news_context"]["affects_orders"] is False


def test_news_context_marks_conflicting_headlines_unclear_and_maps_xbt():
    candidates = [{"symbol": "XBT/EUR", "score": 50}]
    news = {"headlines": [
        {"symbols": ["BTC"], "sentiment": "positive", "age_hours": 1, "source": "A"},
        {"symbols": ["BTC"], "sentiment": "negative", "age_hours": 1, "source": "B"},
    ]}
    result = enrich_opportunities_with_news(candidates, news)
    assert result[0]["news_context"]["label"] == "mixed_or_unclear"
    assert result[0]["news_context"]["headline_count"] == 2


def test_missing_or_undated_news_is_not_treated_as_fresh():
    result = enrich_opportunities_with_news(
        [{"symbol": "ALGO/EUR", "score": 30}],
        {"headlines": [
            {"symbols": ["ALGO"], "sentiment": "positive", "age_hours": None, "source": "A"}
        ]},
    )
    context = result[0]["news_context"]
    assert context["positive_weight"] == 0.25
    assert context["label"] == "mixed_or_unclear"
    assert context["affects_orders"] is False


def test_news_context_handles_no_matching_headlines():
    result = enrich_opportunities_with_news(
        [{"symbol": "ALGO/EUR", "score": 30}], {"headlines": []}
    )
    assert result[0]["news_context"]["label"] == "no_recent_news"
