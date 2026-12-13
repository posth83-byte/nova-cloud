from trading.intraday_intelligence import (
    build_news_symbol_map,
    has_fresh_negative_news,
    news_priority_adjustment,
    should_take_profit_exit,
    profit_trailing_drawdown_pct,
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


def test_15_minute_exit_requires_conservative_net_profit_after_fees():
    from datetime import datetime, timedelta, timezone

    now = datetime.now(timezone.utc)
    position = {
        "opened_at": (now - timedelta(minutes=16)).isoformat(),
        "quantity": "10",
        "cost_basis_sek": "10.00",
        "peak_bid_eur": "1.60",
    }
    # 1.5 EUR bid * 11 SEK/EUR, less the 0.5% sell collar and 0.4% fee
    # gives 163.36 SEK, comfortably above the 101 SEK target basis + 1%.
    assert should_take_profit_exit(
        position, bid_eur=1.5, eur_sek=11.0, fee_rate=0.004, now=now,
        trend_weakening=True,
    )


def test_15_minute_exit_accepts_smaller_net_profit_after_all_costs():
    from datetime import datetime, timedelta, timezone

    now = datetime.now(timezone.utc)
    position = {
        "opened_at": (now - timedelta(minutes=16)).isoformat(),
        "quantity": "100",
        "cost_basis_sek": "10.00",
        "peak_bid_eur": str(bid * 1.02),
    }
    # Conservative net proceeds are 1005 SEK: above the 0.4% target
    # (1004 SEK), but below the former 1% target (1010 SEK).
    target_net_sek = 1005.0
    bid = target_net_sek / (100 * 11.0 * (1.0 - 0.005) * (1.0 - 0.004))
    assert should_take_profit_exit(
        position, bid_eur=bid, eur_sek=11.0, fee_rate=0.004, now=now,
        trend_weakening=True,
    )


def test_15_minute_exit_does_not_force_a_loss_or_sell_too_early():
    from datetime import datetime, timedelta, timezone

    now = datetime.now(timezone.utc)
    position = {
        "opened_at": (now - timedelta(minutes=14)).isoformat(),
        "quantity": "10",
        "cost_basis_sek": "10.00",
    }
    assert not should_take_profit_exit(
        position, bid_eur=0.9, eur_sek=11.0, fee_rate=0.004, now=now
    )
    position["opened_at"] = (now - timedelta(minutes=20)).isoformat()
    assert not should_take_profit_exit(
        position, bid_eur=0.9, eur_sek=11.0, fee_rate=0.004, now=now
    )


def test_loss_exit_requires_material_net_drawdown_and_confirmed_momentum():
    from datetime import datetime, timezone
    from trading.intraday_intelligence import should_exit_on_confirmed_risk

    position = {"quantity": "10", "cost_basis_sek": "100"}
    common = {
        "bid_eur": 9.0,
        "eur_sek": 11.0,
        "fee_rate": 0.004,
        "max_loss_pct": 0.03,
    }
    # Routine bearish momentum is not enough when net loss is below the threshold.
    assert not should_exit_on_confirmed_risk(
        position, momentum_confirmed=True, **common
    )
    # A deep net loss is still not sold on a single weak crossover.
    assert not should_exit_on_confirmed_risk(
        position, momentum_confirmed=False,
        bid_eur=8.5, eur_sek=11.0, fee_rate=0.004, max_loss_pct=0.03,
    )
    # Deep loss plus confirmed bearish momentum permits a risk exit.
    assert should_exit_on_confirmed_risk(
        position, momentum_confirmed=True,
        bid_eur=8.5, eur_sek=11.0, fee_rate=0.004, max_loss_pct=0.03,
    )


def test_profit_target_is_not_an_automatic_sell_while_trend_is_still_strong():
    from datetime import datetime, timedelta, timezone

    now = datetime.now(timezone.utc)
    position = {
        "opened_at": (now - timedelta(minutes=30)).isoformat(),
        "quantity": "10",
        "cost_basis_sek": "10.00",
        "peak_bid_eur": "1.60",
    }
    # Even well above the minimum net target, keep holding until trend weakens.
    assert not should_take_profit_exit(
        position, bid_eur=1.5, eur_sek=11.0, fee_rate=0.004, now=now,
        trend_weakening=False,
    )
    assert should_take_profit_exit(
        position, bid_eur=1.5, eur_sek=11.0, fee_rate=0.004, now=now,
        trend_weakening=True,
    )



def test_profit_exit_requires_peak_retracement_as_well_as_weakening_trend():
    from datetime import datetime, timedelta, timezone

    now = datetime.now(timezone.utc)
    position = {
        "opened_at": (now - timedelta(minutes=30)).isoformat(),
        "quantity": "10",
        "cost_basis_sek": "10.00",
        "peak_bid_eur": "1.60",
    }
    common = {
        "position": position,
        "eur_sek": 11.0,
        "fee_rate": 0.004,
        "now": now,
        "trend_weakening": True,
        "trailing_drawdown_pct": 0.01,
    }
    # A weakening signal alone must not sell while price is still near its peak.
    assert not should_take_profit_exit(bid_eur=1.59, **common)
    # A confirmed pullback from the high-water mark can release the profit exit.
    assert should_take_profit_exit(bid_eur=1.50, **common)


def test_profit_trailing_distance_expands_with_volatility():
    calm = [{"high": 100.5, "low": 99.5, "close": 100} for _ in range(8)]
    volatile = [{"high": 104, "low": 96, "close": 100} for _ in range(8)]
    assert profit_trailing_drawdown_pct(calm) < profit_trailing_drawdown_pct(volatile)
    assert 0.008 <= profit_trailing_drawdown_pct(calm) <= 0.025
    assert 0.008 <= profit_trailing_drawdown_pct(volatile) <= 0.025
