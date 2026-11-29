from trading.intraday_intelligence import (
    build_news_symbol_map,
    has_fresh_negative_news,
    news_priority_adjustment,
)


def test_news_is_indexed_by_coin_symbol():
    rows = [{"symbols": ["SOL", "SOL"], "sentiment": "positive", "age_hours": 1}]
    indexed = build_news_symbol_map(rows)
    assert indexed["SOL"] == rows


def test_fresh_negative_news_vetoes_only_new_buy():
    assert has_fresh_negative_news([
        {"sentiment": "negative", "age_hours": 2}
    ])
    assert not has_fresh_negative_news([
        {"sentiment": "negative", "age_hours": 30}
    ])
    assert not has_fresh_negative_news([
        {"sentiment": "mixed_or_unclear", "age_hours": 1}
    ])


def test_news_adjusts_ranking_but_never_supplies_a_trade_signal():
    assert news_priority_adjustment([
        {"sentiment": "positive", "age_hours": 1}
    ]) == 4.0
    assert news_priority_adjustment([
        {"sentiment": "negative", "age_hours": 1}
    ]) == -8.0
    assert news_priority_adjustment([
        {"sentiment": "positive", "age_hours": 1}
        for _ in range(10)
    ]) == 8.0
    assert news_priority_adjustment([
        {"sentiment": "negative", "age_hours": 1}
        for _ in range(10)
    ]) == -12.0


def test_missing_or_invalid_news_age_is_not_fresh():
    assert not has_fresh_negative_news([{"sentiment": "negative"}])
    assert news_priority_adjustment([
        {"sentiment": "positive", "age_hours": "bad"}
    ]) == 0.0
