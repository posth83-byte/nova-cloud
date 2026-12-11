"""Paper-only momentum strategy research with fee-aware fixed-horizon outcomes."""
from __future__ import annotations

from math import isfinite
from statistics import median
from typing import Any


_VARIANTS = {
    "current": {
        "rsi_min": 48.0, "rsi_max": 72.0,
        "momentum_3_min": 0.15, "momentum_3_max": 4.0,
        "momentum_6_min": 0.65, "momentum_6_max": 6.0,
        "momentum_12_min": 1.50, "hourly_min": 2.50,
        "positive_bars_min": 4,
    },
    "balanced_shadow": {
        "rsi_min": 45.0, "rsi_max": 75.0,
        "momentum_3_min": 0.10, "momentum_3_max": 4.0,
        "momentum_6_min": 0.35, "momentum_6_max": 6.0,
        "momentum_12_min": 0.90, "hourly_min": 1.50,
        "positive_bars_min": 3,
    },
    "relaxed_shadow": {
        "rsi_min": 45.0, "rsi_max": 78.0,
        "momentum_3_min": 0.05, "momentum_3_max": 4.0,
        "momentum_6_min": 0.20, "momentum_6_max": 6.0,
        "momentum_12_min": 0.60, "hourly_min": 1.00,
        "positive_bars_min": 3,
    },
}


def _passes_variant(metrics: dict[str, Any], thresholds: dict[str, Any]) -> bool:
    try:
        return bool(
            float(metrics["ema12"]) > float(metrics["ema36"]) * 1.0005
            and float(metrics["close"]) > float(metrics["ema12"])
            and thresholds["rsi_min"] <= float(metrics["rsi"]) <= thresholds["rsi_max"]
            and thresholds["momentum_3_min"] <= float(metrics["momentum_3_pct"]) <= thresholds["momentum_3_max"]
            and thresholds["momentum_6_min"] <= float(metrics["momentum_6_pct"]) <= thresholds["momentum_6_max"]
            and float(metrics["momentum_12_pct"]) >= thresholds["momentum_12_min"]
            and float(metrics["momentum_12_pct"]) >= thresholds["hourly_min"]
            and int(metrics["positive_bars_6"]) >= thresholds["positive_bars_min"]
            and float(metrics["volatility_pct"]) <= 2.5
            and 0.0 <= float(metrics["distance_from_ema12_pct"]) <= 2.0
        )
    except (KeyError, TypeError, ValueError, OverflowError):
        return False


def run_momentum_shadow_research(
    candles: list[dict[str, Any]],
    *,
    spread_pct: float = 0.20,
    fee_rate: float = 0.01,
    slippage_rate: float = 0.0015,
    hold_bars: tuple[int, ...] = (3, 6, 12),
) -> dict[str, Any]:
    """Compare fixed-horizon paper signals on the final 30% of candles.

    This is not a full execution simulator: it does not model exchange minimums,
    order-book depth, partial fills, or changing spreads. It does include both
    sides of the supplied fee, spread and slippage assumptions.
    """
    if not isfinite(spread_pct) or not 0 <= spread_pct <= 5:
        raise ValueError("Ogiltigt spreadantagande.")
    if not isfinite(fee_rate) or not 0 <= fee_rate <= 0.05:
        raise ValueError("Ogiltigt avgiftsantagande.")
    if not isfinite(slippage_rate) or not 0 <= slippage_rate <= 0.05:
        raise ValueError("Ogiltigt slippageantagande.")
    if (not hold_bars or len(set(hold_bars)) != len(hold_bars)
            or any(not isinstance(value, int) or value < 1 for value in hold_bars)):
        raise ValueError("Ogiltiga simulerade innehavstider.")

    clean = []
    for candle in candles:
        try:
            timestamp = int(candle["timestamp"])
            close = float(candle["close"])
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
        if timestamp > 0 and isfinite(close) and close > 0:
            clean.append({"timestamp": timestamp, "close": close})
    clean.sort(key=lambda row: row["timestamp"])
    unique = {row["timestamp"]: row for row in clean}
    clean = [unique[key] for key in sorted(unique)]
    max_horizon = max(hold_bars)
    if len(clean) < 37 + max_horizon + 20:
        raise ValueError("För få giltiga ljusstakar för skugganalys.")

    split = max(37, int(len(clean) * 0.70))
    if len(clean) - split <= max_horizon:
        raise ValueError("För kort out-of-sample-period.")

    from trading.worker import _momentum_entry_diagnostics

    spread = spread_pct / 100.0
    slippage = slippage_rate
    results: dict[str, Any] = {}
    # Calculate indicators once per out-of-sample candle, then reuse them for
    # every threshold variant and holding horizon. This keeps hourly research
    # inexpensive on the free Render instance.
    signal_indices: dict[str, list[int]] = {
        variant_name: [] for variant_name in _VARIANTS
    }
    for index in range(split, len(clean) - min(hold_bars)):
        diagnostics = _momentum_entry_diagnostics(clean[:index + 1])
        metrics = diagnostics.get("metrics") or {}
        for variant_name, thresholds in _VARIANTS.items():
            if _passes_variant(metrics, thresholds):
                signal_indices[variant_name].append(index)

    for variant_name, thresholds in _VARIANTS.items():
        horizon_results = {}
        for horizon in hold_bars:
            net_returns = []
            gross_returns = []
            next_entry_allowed = split - 1
            for index in signal_indices[variant_name]:
                if index <= next_entry_allowed or index + horizon >= len(clean):
                    continue
                entry_close = clean[index]["close"]
                exit_close = clean[index + horizon]["close"]
                entry_fill = entry_close * (1.0 + spread / 2.0) * (1.0 + slippage)
                exit_fill = exit_close * (1.0 - spread / 2.0) * (1.0 - slippage)
                entry_total = entry_fill * (1.0 + fee_rate)
                exit_net = exit_fill * (1.0 - fee_rate)
                net_return = ((exit_net / entry_total) - 1.0) * 100.0
                gross_return = ((exit_close / entry_close) - 1.0) * 100.0
                if not (isfinite(net_return) and isfinite(gross_return)):
                    continue
                net_returns.append(net_return)
                gross_returns.append(gross_return)
                next_entry_allowed = index + horizon

            count = len(net_returns)
            winners = sum(value > 0 for value in net_returns)
            losers = sum(value < 0 for value in net_returns)
            average = sum(net_returns) / count if count else None
            horizon_results[f"{horizon * 5}m"] = {
                "signals": count,
                "profitable": winners,
                "losing": losers,
                "breakeven": count - winners - losers,
                "win_rate_pct": round(winners / count * 100.0, 2) if count else None,
                "average_net_return_pct": round(average, 4) if average is not None else None,
                "median_net_return_pct": round(median(net_returns), 4) if count else None,
                "average_gross_move_pct": round(sum(gross_returns) / count, 4) if count else None,
                "positive_expectancy": bool(average is not None and average > 0),
            }
        results[variant_name] = {
            "thresholds": dict(thresholds),
            "horizons": horizon_results,
        }

    return {
        "mode": "paper_shadow_research_only",
        "execution_enabled": False,
        "orders_enabled": False,
        "withdrawals_enabled": False,
        "sample": {
            "candles": len(clean),
            "in_sample_candles": split,
            "out_of_sample_candles": len(clean) - split,
            "out_of_sample_start": clean[split]["timestamp"],
            "out_of_sample_end": clean[-1]["timestamp"],
        },
        "assumptions": {
            "spread_pct": spread_pct,
            "fee_rate_per_side": fee_rate,
            "slippage_rate_per_side": slippage_rate,
            "fee_and_slippage_applied_on_both_sides": True,
            "minimum_order_and_depth_simulated": False,
            "horizons_minutes": [value * 5 for value in hold_bars],
        },
        "variants": results,
        "note": (
            "Skugganalys på sista 30 % av historiken. Inga order skickas. "
            "Aktuell spread används som historisk approximation. Fasta horisonter ersätter inte botens exitlogik; "
            "kandidater måste verifieras över fler perioder innan live-regler kan ändras."
        ),
    }
