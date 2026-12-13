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


def profit_trailing_drawdown_pct(candles: list[dict[str, Any]], *, multiplier: float = 1.5) -> float:
    """Adapt the profit trailing distance to recent candle range, within safe bounds."""
    ranges = []
    for candle in (candles or [])[-12:]:
        try:
            high = float(candle["high"])
            low = float(candle["low"])
            close = float(candle["close"])
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
        if all(__import__("math").isfinite(v) for v in (high, low, close)) and close > 0 and high >= low > 0:
            ranges.append((high - low) / close)
    if len(ranges) < 4:
        return 0.012
    average_range = sum(ranges) / len(ranges)
    return max(0.008, min(0.025, average_range * multiplier))


def should_take_profit_exit(
    position: dict[str, Any],
    *,
    bid_eur: float,
    eur_sek: float,
    fee_rate: float,
    now,
    min_hold_minutes: float = 15.0,
    min_profit_sek: float = 1.0,
    min_profit_pct: float = 0.004,
    sell_price_buffer_pct: float = 0.005,
    trend_weakening: bool = False,
    trailing_drawdown_pct: float = 0.012,
) -> bool:
    """Exit only after net target, trend weakening, and a volatility-adjusted pullback."""

    from datetime import datetime, timezone

    try:
        opened = datetime.fromisoformat(str(position.get("opened_at") or ""))
        if opened.tzinfo is None:
            opened = opened.replace(tzinfo=timezone.utc)
        current = now if now.tzinfo else now.replace(tzinfo=timezone.utc)
        age_minutes = (current - opened).total_seconds() / 60.0
        quantity = float(position["quantity"])
        cost_basis_per_unit = float(position["cost_basis_sek"])
        bid = float(bid_eur)
        fx = float(eur_sek)
        fee = float(fee_rate)
        buffer = float(sell_price_buffer_pct)
        peak_bid = float(position.get("peak_bid_eur") or bid)
        trailing = float(trailing_drawdown_pct)
    except (KeyError, TypeError, ValueError, OverflowError):
        return False

    values = (age_minutes, quantity, cost_basis_per_unit, bid, fx, fee, buffer, peak_bid, trailing)
    if any(not __import__("math").isfinite(value) for value in values):
        return False
    if age_minutes < min_hold_minutes or quantity <= 0 or cost_basis_per_unit <= 0:
        return False
    if not trend_weakening:
        return False
    if bid <= 0 or fx <= 0 or peak_bid <= bid or not 0 <= fee < 1 or not 0 <= buffer < 1:
        return False
    if not 0 < trailing < 0.10 or (peak_bid - bid) / peak_bid < trailing:
        return False

    cost_total_sek = quantity * cost_basis_per_unit
    # Use the same conservative price collar as the IOC sell order, then
    # deduct the expected exchange fee before comparing net realized value.
    net_sell_value_sek = quantity * bid * (1.0 - buffer) * fx * (1.0 - fee)
    required_profit_sek = max(min_profit_sek, cost_total_sek * min_profit_pct)
    return net_sell_value_sek - cost_total_sek >= required_profit_sek


def should_exit_on_confirmed_risk(
    position: dict[str, Any],
    *,
    bid_eur: float,
    eur_sek: float,
    fee_rate: float,
    momentum_confirmed: bool,
    max_loss_pct: float = 0.03,
    sell_price_buffer_pct: float = 0.005,
) -> bool:
    """Allow a loss exit only for a material net drawdown plus confirmed bearish momentum.

    A routine bearish candle/crossover is not enough to liquidate a position.
    The threshold is evaluated after conservative sell-price buffer and fee.
    """
    try:
        quantity = float(position["quantity"])
        basis = float(position["cost_basis_sek"])
        bid = float(bid_eur)
        fx = float(eur_sek)
        fee = float(fee_rate)
        buffer = float(sell_price_buffer_pct)
        loss_limit = float(max_loss_pct)
    except (KeyError, TypeError, ValueError, OverflowError):
        return False

    values = (quantity, basis, bid, fx, fee, buffer, loss_limit)
    if any(not __import__("math").isfinite(value) for value in values):
        return False
    if not momentum_confirmed or quantity <= 0 or basis <= 0 or bid <= 0 or fx <= 0:
        return False
    if not 0 <= fee < 1 or not 0 <= buffer < 1 or not 0 < loss_limit < 1:
        return False

    cost_total_sek = quantity * basis
    conservative_net_value = quantity * bid * fx * (1.0 - buffer) * (1.0 - fee)
    return conservative_net_value <= cost_total_sek * (1.0 - loss_limit)


