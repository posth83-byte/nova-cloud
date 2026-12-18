"""Autonomous, fail-closed Kraken Spot live worker.

Uses the same closed-candle SMA cross as the paper worker, but keeps a
separate SEK ledger, journals every order before submission, and never
retries an ambiguous exchange outcome.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import os
import re
from decimal import Decimal, ROUND_DOWN, ROUND_UP, ROUND_HALF_UP
import uuid
from typing import Any

from trading.kraken_monitor import (
    KrakenPublicAPIError, fetch_ohlc_candles, scan_markets,
    value_account_balances,
)
from trading.strategy import StrategyDataError, fetch_eur_sek_rate
from trading.opportunity_radar import rank_opportunities
from trading.news_radar import build_news_radar
from trading.intraday_intelligence import (
    build_news_symbol_map, news_priority_adjustment, has_fresh_negative_news,
    should_take_profit_exit, should_exit_on_confirmed_risk,
    profit_trailing_drawdown_pct,
)
from trading.momentum_shadow import run_momentum_shadow_research

from trading.worker import (
    _cross_signal, _momentum_entry_signal, _momentum_entry_diagnostics,
    _momentum_exit_signal, _select_watchlist, MAX_WATCHLIST,
)
from trading.kraken_private import (
    KrakenPrivateAPIError,
    get_account_balances,
    get_open_orders,
    run_read_only_preflight,
    validate_limit_order,
)
from trading.live_engine import (
    LiveExecutionError,
    execute_journaled_limit_order,
    reconcile_order_intent,
)
from trading.live_store import (
    LiveStoreError,
    get_order_intent,
    list_unapplied_order_intents,
    load_or_create_live_state,
    mark_order_ledger_applied,
    record_trade_event,
    save_live_state,
)

MAX_OPEN_POSITIONS = 3
MAX_SPREAD_PCT = 0.35
# Existing positions may still be exited through a bounded IOC limit when the
# spread is wider than the entry filter. Above 1.0% we wait for better liquidity.
MAX_SELL_SPREAD_PCT = Decimal("1.00")
MAX_PROFIT_EXIT_SPREAD_PCT = Decimal("1.25")
MIN_TURNOVER_EUR = 10_000.0
# Keep the best 15 opportunities on every tick and use the remaining slots
# for oldest-first coverage. Scanning 30 markets per six-minute tick shortens
# the full-universe refresh cycle while keeping requests bounded and sequential.
MAX_LIVE_WATCHLIST = 30
LIVE_PRIORITY_MARKETS = 15
# IOC exits must be marketable against a slightly moving order book. Keep a
# strict 0.5% price collar so the remainder is canceled rather than selling
# at an unbounded market price.
# IOC entry limits must cross a slightly moving ask without chasing
# beyond a strict 0.5% collar. Position sizing uses this buffered limit price.
BUY_IOC_PRICE_BUFFER = Decimal("0.005")
# IOC exits use the matching bounded collar below the sampled bid.
SELL_IOC_PRICE_BUFFER = Decimal("0.005")
ZERO = Decimal("0")
CENT = Decimal("0.01")


class LiveWorkerError(RuntimeError):
    """A safe, fail-closed live worker error."""


def _restricted_asset_from_kraken_error(error: Any) -> str | None:
    """Extract an asset ticker only from Kraken's explicit regional trade restriction."""
    message = str(error or "").upper()
    if "EACCOUNT:INVALID PERMISSIONS" not in message:
        return None
    match = re.search(
        r":([A-Z0-9]{2,20})\s+TRADING RESTRICTED FOR\s+[A-Z]{2}\b",
        message,
    )
    return match.group(1) if match else None


def _d(value: Any) -> Decimal:
    result = Decimal(str(value))
    if not result.is_finite():
        raise LiveWorkerError("Ogiltigt numeriskt värde i livehandeln.")
    return result


def _build_position_marks(
    positions: dict[str, Any],
    markets: dict[str, dict[str, Any]],
    balances: dict[str, Any],
    eur_sek: Decimal,
) -> tuple[dict[str, Decimal], list[str], list[str]]:
    """Price every held position where possible without making one missing EUR pair fatal.

    Direct EUR markets are preferred. For a held asset without a direct EUR
    pair, use Kraken's account valuation (which can convert USD markets to EUR).
    An asset still lacking a trustworthy mark remains explicitly unpriced.
    """
    marks: dict[str, Decimal] = {}
    for symbol, row in markets.items():
        try:
            price = _d(row.get("last") or "0")
        except (TypeError, ValueError, ArithmeticError, LiveWorkerError):
            continue
        if price > ZERO:
            marks[str(symbol).upper()] = price * eur_sek

    missing_eur_markets = sorted(
        str(symbol).upper()
        for symbol in positions
        if str(symbol).upper() not in markets
    )
    if missing_eur_markets:
        try:
            valuation = value_account_balances(balances, float(eur_sek))
        except Exception:
            # A failed secondary valuation must not prevent exits on valid EUR pairs.
            valuation = {}
        prices_by_asset = {
            str(row.get("asset") or "").upper(): row
            for row in (valuation.get("assets") or [])
            if isinstance(row, dict)
        }
        for symbol in missing_eur_markets:
            position = positions.get(symbol) or positions.get(symbol.upper()) or {}
            asset = str(position.get("base_asset") or "").upper()
            row = prices_by_asset.get(asset)
            if not row:
                continue
            try:
                price_eur = _d(row.get("price_eur") or "0")
            except (TypeError, ValueError, ArithmeticError, LiveWorkerError):
                continue
            if price_eur > ZERO:
                marks[symbol] = price_eur * eur_sek

    unpriced_positions = sorted(
        str(symbol).upper() for symbol in positions
        if str(symbol).upper() not in marks
    )
    return marks, missing_eur_markets, unpriced_positions


def _remove_positions_absent_from_exchange(
    positions: dict[str, Any], balances: dict[str, Any],
    pending_symbols: set[str] | list[str] | tuple[str, ...] = (),
) -> tuple[dict[str, Any], list[str]]:
    """Drop stale ledger holdings only when Kraken explicitly reports zero balance.

    Never infer a sale or realized P/L from this cleanup: external/manual fills
    have no verified order cost/fee history in our journal.
    """
    pending = {str(symbol).upper() for symbol in pending_symbols}
    reconciled = dict(positions)
    removed: list[str] = []
    for symbol, position in list(reconciled.items()):
        if str(symbol).upper() in pending or not isinstance(position, dict):
            continue
        base_asset = str(position.get("base_asset") or "").upper()
        if not base_asset or base_asset not in balances:
            continue
        if _d(balances.get(base_asset) or "0") <= ZERO:
            reconciled.pop(symbol, None)
            removed.append(str(symbol))
    return reconciled, sorted(removed)


def _round_money(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_HALF_UP)



LOSS_REENTRY_COOLDOWN_MINUTES = 60
PROFIT_REENTRY_COOLDOWN_MINUTES = 20
MIN_LIVE_HOURLY_MOMENTUM_PCT = 1.5


def _live_entry_has_cost_edge(candles: list[dict[str, Any]]) -> bool:
    """Require stronger 60-minute momentum before risking a live round trip."""
    closes = []
    for row in candles:
        try:
            close = float(row["close"])
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
        if close > 0 and __import__("math").isfinite(close):
            closes.append(close)
    if len(closes) < 13:
        return False
    return ((closes[-1] / closes[-13]) - 1.0) * 100.0 >= MIN_LIVE_HOURLY_MOMENTUM_PCT


def _loss_reentry_cooldown_active(
    state: dict[str, Any], symbol: str, now: datetime
) -> bool:
    """Block rapid same-coin re-entry after any full exit; losses keep the longer cooldown."""
    key = str(symbol).upper()
    cooldowns = (
        state.get("symbol_reentry_cooldowns") or {},
        state.get("symbol_loss_cooldowns") or {},
    )
    current = now if now.tzinfo else now.replace(tzinfo=timezone.utc)
    for mapping in cooldowns:
        raw = mapping.get(key)
        if not raw:
            continue
        try:
            until = datetime.fromisoformat(str(raw))
            if until.tzinfo is None:
                until = until.replace(tzinfo=timezone.utc)
            if until > current:
                return True
        except (TypeError, ValueError):
            continue
    return False

def _buying_allowed(state: dict[str, Any]) -> bool:
    """Central hard gate for new entries; sell-only re-arm never enables buys."""
    return not bool(state.get("sell_only_mode"))


def _clear_legacy_daily_loss_flags(state: dict[str, Any]) -> bool:
    """Remove obsolete 2% daily-loss UI flags without touching live risk controls."""
    legacy_keys = (
        "buy_blocked_reason",
        "buy_blocked_day_key",
        "daily_loss_review",
        "daily_loss_review_reason",
    )
    changed = False
    for key in legacy_keys:
        if key in state:
            state.pop(key, None)
            changed = True
    worker = dict(state.get("worker") or {})
    for key in legacy_keys:
        if key in worker:
            worker.pop(key, None)
            changed = True
    if changed:
        state["worker"] = worker
    return changed


def _market_is_monitorable(spread_pct: Decimal, turnover_eur: Decimal, held_position: bool) -> bool:
    """Keep every held asset under candle surveillance; execution filters remain separate."""
    if spread_pct > Decimal(str(MAX_SPREAD_PCT)) and not held_position:
        return False
    if turnover_eur < Decimal(str(MIN_TURNOVER_EUR)) and not held_position:
        return False
    return True


def _below_exchange_minimum(quantity: Decimal, limit_price: Decimal, market: dict[str, Any]) -> bool:
    """Check Kraken's hard volume and quote-cost minimums before validation."""
    min_qty = _d(market.get("min_order_qty") or 0)
    min_cost = _d(market.get("min_cost_quote") or 0)
    return quantity <= ZERO or quantity < min_qty or quantity * limit_price < min_cost

def _position_is_tradeable(position: dict[str, Any], market: dict[str, Any] | None) -> bool | None:
    """Return True for sellable holdings, False for dust, and None when uncertain.

    Unknown market metadata fails closed: it must never make an existing
    position eligible for another buy.
    """
    try:
        if not isinstance(position, dict) or not isinstance(market, dict):
            return None
        if "min_order_qty" not in market or "min_cost_quote" not in market:
            return None
        quantity = _d(position.get("quantity") or "0")
        bid = _d(market.get("bid") or "0")
        min_qty = _d(market.get("min_order_qty"))
        min_cost = _d(market.get("min_cost_quote"))
        if (
            quantity < ZERO or bid <= ZERO or min_qty < ZERO or min_cost < ZERO
            or (min_qty <= ZERO and min_cost <= ZERO)
        ):
            return None
        conservative_limit = bid * (Decimal("1") - SELL_IOC_PRICE_BUFFER)
        if conservative_limit <= ZERO:
            return None
        return not _below_exchange_minimum(quantity, conservative_limit, market)
    except (TypeError, ValueError, ArithmeticError, LiveWorkerError):
        return None


def _position_slot_counts(
    positions: dict[str, Any],
    markets: list[dict[str, Any]] | dict[str, dict[str, Any]],
    pending_symbols: set[str] | list[str] | tuple[str, ...] = (),
) -> dict[str, int]:
    """Count only positions that can meet Kraken's sell minimum at the conservative IOC limit price.

    Dust remains in the ledger and exit surveillance, but it does not consume
    an active trading slot. Missing/invalid market data and pending orders are
    counted as occupied so uncertainty can never create extra buying capacity.
    """
    market_by_symbol = (
        {str(key).upper(): value for key, value in markets.items()}
        if isinstance(markets, dict)
        else {
            str(row.get("symbol") or "").upper(): row
            for row in markets if isinstance(row, dict)
        }
    )
    pending = {str(symbol).upper() for symbol in pending_symbols}
    active = 0
    residuals = 0
    unknown = 0
    for symbol, position in positions.items():
        key = str(symbol).upper()
        if key in pending:
            active += 1
            unknown += 1
            continue
        tradeability = _position_is_tradeable(position, market_by_symbol.get(key))
        if tradeability is False:
            residuals += 1
        else:
            active += 1
            if tradeability is None:
                unknown += 1
    return {
        "active_position_count": active,
        "untradeable_residual_count": residuals,
        "unknown_position_count": unknown,
    }

def _sell_minimum_blocker(
    quantity: Decimal, limit_price: Decimal, market: dict[str, Any]
) -> dict[str, str]:
    """Describe, without altering, why a residual cannot meet Kraken's sell minimum."""
    min_qty = _d(market.get("min_order_qty") or 0)
    min_cost = _d(market.get("min_cost_quote") or 0)
    order_value = quantity * limit_price
    reasons = []
    if quantity <= ZERO or quantity < min_qty:
        reasons.append("min_order_qty")
    if order_value < min_cost:
        reasons.append("min_cost_quote")
    return {
        "quantity": format(quantity, "f"),
        "estimated_value_eur": format(order_value, "f"),
        "minimum_quantity": format(min_qty, "f"),
        "minimum_value_eur": format(min_cost, "f"),
        "reason": "+".join(reasons) or "unknown_exchange_minimum",
    }


def _minimum_buy_budget_eur(
    markets: list[dict[str, Any]],
    held_symbols: set[str],
    *,
    fee_rate: Decimal,
    slippage_rate: Decimal,
) -> Decimal | None:
    """Return the cheapest affordable new-entry budget, excluding held pairs.

    Includes the bounded IOC price collar and estimated fee/slippage reserve.
    Existing holdings are deliberately excluded so low EUR cash can never
    disable their sell surveillance or exit execution.
    """
    held = {str(symbol).upper() for symbol in held_symbols}
    requirements: list[Decimal] = []
    reserve = Decimal("1") + BUY_IOC_PRICE_BUFFER + fee_rate + slippage_rate
    for row in markets:
        symbol = str(row.get("symbol") or "").upper()
        if not symbol or symbol in held:
            continue
        try:
            ask = _d(row.get("ask") or 0)
            min_qty = _d(row.get("min_order_qty") or 0)
            min_cost = _d(row.get("min_cost_quote") or 0)
        except (TypeError, ValueError, ArithmeticError, LiveWorkerError):
            continue
        if ask <= ZERO:
            continue
        minimum = max(min_cost, min_qty * ask)
        if minimum > ZERO:
            requirements.append(minimum * reserve)
    return min(requirements) if requirements else None


def _minimum_aware_buy_quantity(
    raw_quantity: Decimal,
    limit_price: Decimal,
    market: dict[str, Any],
    *,
    lot_decimals: int,
    spend_budget_sek: Decimal,
    eur_sek: Decimal,
    fee_rate: Decimal,
    slippage_rate: Decimal,
) -> Decimal:
    """Round up a just-short exchange minimum only when the real cash budget covers it."""
    lot = Decimal(1).scaleb(-int(lot_decimals))
    quantity = raw_quantity.quantize(lot, rounding=ROUND_DOWN)
    min_qty = _d(market.get("min_order_qty") or 0)
    min_cost = _d(market.get("min_cost_quote") or 0)
    required = max(min_qty, min_cost / limit_price if min_cost > ZERO else ZERO)
    if required <= ZERO or not (
        quantity < min_qty or quantity * limit_price < min_cost
    ):
        return quantity
    required = required.quantize(lot, rounding=ROUND_UP)
    required_cost_sek = (
        required * limit_price * eur_sek
        * (Decimal("1") + fee_rate + slippage_rate)
    )
    if required_cost_sek <= spend_budget_sek:
        return required
    return quantity


def _is_transient_private_error(error: Any) -> bool:
    """Recognize retryable Kraken transport/rate-limit failures, not auth or permission errors."""
    message = str(error or "").lower()
    return (
        "kunde inte verifieras" in message
        or "http 429" in message
        or bool(re.search(r"http 5[0-9]{2}", message))
        or "eapi:rate limit exceeded" in message
        or "eservice:unavailable" in message
    )


def _open_order_matches_pair(
    open_orders: dict[str, Any], pair: str, symbol: str
) -> bool:
    """Block only an order on this pair; an unidentifiable open order fails closed locally."""
    expected = {
        str(value or "").upper().replace("/", "").replace(".", "")
        for value in (pair, symbol)
    }
    for order in (open_orders or {}).values():
        if not isinstance(order, dict):
            return True
        descr = order.get("descr") or {}
        if not isinstance(descr, dict):
            descr = {}
        existing = str(
            descr.get("pair") or order.get("pair") or ""
        ).upper().replace("/", "").replace(".", "")
        if not existing:
            return True
        if existing in expected:
            return True
    return False


def _sell_spread_allowed(
    spread_pct: Decimal, *, profitable_exit: bool = False
) -> bool:
    """A fee- and buffer-checked profit exit may use the live bid despite a wider spread.

    Risk-only exits retain the spread ceiling: do not pay an excessive liquidity
    penalty to realize a loss unless the position is already beyond its hard risk limit.
    All exits still use the bounded IOC price collar and Kraken minimum checks.
    """
    if profitable_exit:
        return spread_pct <= MAX_PROFIT_EXIT_SPREAD_PCT
    return spread_pct <= MAX_SELL_SPREAD_PCT


def _position_exit_diagnostic(
    position: dict[str, Any],
    market: dict[str, Any],
    *,
    eur_sek: Decimal,
    fee_rate: Decimal,
    now: datetime,
    cross_down: bool,
    momentum_exit: bool,
    take_profit_exit: bool,
    risk_exit: bool,
) -> dict[str, Any]:
    """Explain why a held position is or is not currently eligible for an exit."""
    try:
        quantity = _d(position.get("quantity") or "0")
        basis_per_unit = _d(position.get("cost_basis_sek") or "0")
        bid = _d(market.get("bid") or "0")
        spread = _d(market.get("spread_pct") or "0")
        fee = _d(fee_rate)
        opened = datetime.fromisoformat(str(position.get("opened_at") or ""))
        if opened.tzinfo is None:
            opened = opened.replace(tzinfo=timezone.utc)
        current = now if now.tzinfo else now.replace(tzinfo=timezone.utc)
        age_minutes = max(0.0, (current - opened).total_seconds() / 60.0)
        cost_sek = quantity * basis_per_unit
        conservative_net_sek = (
            quantity * bid * eur_sek
            * (Decimal("1") - SELL_IOC_PRICE_BUFFER)
            * (Decimal("1") - fee)
        )
        net_pnl_sek = conservative_net_sek - cost_sek
        target_sek = max(Decimal("1.00"), cost_sek * Decimal("0.004"))
        spread_ok = _sell_spread_allowed(
            spread, profitable_exit=take_profit_exit
        )
        if take_profit_exit:
            decision = "take_profit_ready" if spread_ok else "take_profit_waiting_for_spread"
        elif risk_exit:
            decision = "confirmed_risk_exit_ready" if spread_ok else "risk_exit_waiting_for_spread"
        elif age_minutes < 15.0:
            decision = "minimum_hold_period"
        elif net_pnl_sek < target_sek:
            decision = "net_profit_target_not_reached"
        elif not (cross_down or momentum_exit):
            decision = "no_bearish_exit_confirmation"
        else:
            decision = "risk_exit_threshold_not_reached"
        return {
            "symbol": str(market.get("symbol") or ""),
            "checked_at": now.isoformat(),
            "age_minutes": round(age_minutes, 1),
            "conservative_net_pnl_sek": format(_round_money(net_pnl_sek), "f"),
            "required_net_profit_sek": format(_round_money(target_sek), "f"),
            "spread_pct": format(spread, "f"),
            "cross_down": bool(cross_down),
            "momentum_exit": bool(momentum_exit),
            "take_profit_ready": bool(take_profit_exit),
            "risk_exit_ready": bool(risk_exit),
            "spread_allowed": bool(spread_ok),
            "decision": decision,
        }
    except (KeyError, TypeError, ValueError, ArithmeticError, LiveWorkerError):
        return {
            "symbol": str(market.get("symbol") or ""),
            "checked_at": now.isoformat(),
            "decision": "exit_diagnostics_unavailable",
        }


def _acquire_lease(
    state: dict[str, Any], revision: int, now: datetime
) -> tuple[dict[str, Any], int, str | None]:
    """Acquire a short database-CAS lease so manual and scheduled ticks cannot overlap."""
    worker = dict(state.get("worker") or {})
    lease_until_raw = worker.get("lease_until")
    if lease_until_raw:
        try:
            lease_until = datetime.fromisoformat(str(lease_until_raw))
            if lease_until.tzinfo is None:
                lease_until = lease_until.replace(tzinfo=timezone.utc)
            if lease_until > now:
                return state, revision, None
        except ValueError:
            # Malformed lease is treated as expired, then replaced atomically.
            pass
    lease_id = uuid.uuid4().hex
    worker["lease_id"] = lease_id
    worker["lease_until"] = (now + timedelta(minutes=6)).isoformat()
    state["worker"] = worker
    return state, save_live_state(state, revision), lease_id


def _clear_lease(state: dict[str, Any]) -> dict[str, Any]:
    worker = dict(state.get("worker") or {})
    worker.pop("lease_id", None)
    worker.pop("lease_until", None)
    state["worker"] = worker
    return state


def _halt(state: dict[str, Any], reason: str) -> dict[str, Any]:
    state["enabled"] = False
    state["emergency_stop"] = True
    state["stop_reason"] = str(reason)[:240]
    state["worker"] = {
        **{key: value for key, value in dict(state.get("worker") or {}).items()
           if key not in {"lease_id", "lease_until"}},
        "status": "emergency_stopped",
        "last_error": str(reason)[:240],
        "last_tick_at": datetime.now(timezone.utc).isoformat(),
    }
    return state


def _apply_intent_fill(
    state: dict[str, Any], intent: dict[str, Any], fx_rate: Decimal,
    exchange_cash_sek: Decimal | None = None,
) -> dict[str, Any]:
    """Apply one confirmed exchange fill exactly once to the live-only ledger."""
    client_id = str(intent["client_order_id"])
    applied = set(state.get("applied_order_ids") or [])
    if client_id in applied:
        return state
    exchange = intent.get("exchange_result") or {}
    quantity = _d(exchange.get("vol_exec") or "0")
    cost_eur = _d(exchange.get("cost") or "0")
    fee_eur = _d(exchange.get("fee") or "0")
    if min(quantity, cost_eur, fee_eur) < ZERO:
        raise LiveWorkerError("Kraken rapporterade negativa avslutsvärden.")
    if quantity > ZERO:
        gross_sek = cost_eur * fx_rate
        fee_sek = fee_eur * fx_rate
        positions = dict(state.get("positions") or {})
        symbol = str(intent["pair_symbol"])
        current_cash = _d(state["cash_sek"])
        realized_is_known = True
        if intent["side"] == "buy":
            total_cost = gross_sek + fee_sek
            # A confirmed Kraken fill is authoritative. During recovery the
            # local ledger may still contain the pre-order cash snapshot.
            if exchange_cash_sek is None and total_cost > current_cash:
                raise LiveWorkerError("Bekräftat köp överstiger livebokens disponibla saldo.")
            old = positions.get(symbol, {})
            old_qty = _d(old.get("quantity") or "0")
            old_basis = _d(old.get("cost_basis_sek") or "0")
            new_qty = old_qty + quantity
            total_basis = old_qty * old_basis + total_cost
            positions[symbol] = {
                "quantity": format(new_qty, "f"),
                "cost_basis_sek": format(total_basis / new_qty, "f"),
                "base_asset": str(intent.get("base_asset") or old.get("base_asset") or ""),
                "opened_at": str(intent.get("updated_at") or datetime.now(timezone.utc).isoformat()),
                **({
                    "basis_estimated": True,
                    "reconciled_from_kraken_balance": bool(
                        old.get("reconciled_from_kraken_balance")
                    ),
                } if old.get("basis_estimated") else {}),
            }
            state["cash_sek"] = format(_round_money(current_cash - total_cost), "f")
            realized = ZERO
        elif intent["side"] == "sell":
            old = positions.get(symbol)
            if not old:
                raise LiveWorkerError("Kraken sålde en tillgång som saknas i livebokens innehav.")
            old_qty = _d(old["quantity"])
            if quantity > old_qty:
                raise LiveWorkerError("Bekräftat sälj överstiger livebokens registrerade innehav.")
            net_proceeds = gross_sek - fee_sek
            basis = _d(old["cost_basis_sek"])
            # Imported Kraken holdings have no verified acquisition history.
            # Do not turn a mark-price estimate into a fabricated realized P/L.
            realized_is_known = not bool(old.get("basis_estimated"))
            realized = net_proceeds - basis * quantity if realized_is_known else ZERO
            try:
                sold_at = datetime.fromisoformat(str(intent.get("updated_at") or ""))
                if sold_at.tzinfo is None:
                    sold_at = sold_at.replace(tzinfo=timezone.utc)
            except (TypeError, ValueError):
                sold_at = datetime.now(timezone.utc)
            remaining = old_qty - quantity
            if remaining == ZERO:
                # A completed exit gets a short re-entry pause to prevent buy/sell
                # churn on the same coin. Verified losses retain the longer pause.
                reentry_cooldowns = dict(state.get("symbol_reentry_cooldowns") or {})
                reentry_cooldowns[symbol.upper()] = (
                    sold_at + timedelta(minutes=PROFIT_REENTRY_COOLDOWN_MINUTES)
                ).isoformat()
                state["symbol_reentry_cooldowns"] = reentry_cooldowns
                positions.pop(symbol, None)
            if remaining > ZERO:
                positions[symbol] = {**old, "quantity": format(remaining, "f")}
            if realized_is_known and realized < ZERO:
                cooldowns = dict(state.get("symbol_loss_cooldowns") or {})
                cooldowns[symbol.upper()] = (
                    sold_at + timedelta(minutes=LOSS_REENTRY_COOLDOWN_MINUTES)
                ).isoformat()
                state["symbol_loss_cooldowns"] = cooldowns
            state["cash_sek"] = format(_round_money(current_cash + net_proceeds), "f")
            if realized_is_known:
                state["realized_pnl_sek"] = format(
                    _round_money(_d(state.get("realized_pnl_sek") or "0") + realized), "f"
                )
        else:
            raise LiveWorkerError("Orderjournalen innehåller en okänd orderriktning.")
        state["positions"] = positions
        trades = list(state.get("trades") or [])
        trades.append({
            "timestamp": str(intent.get("updated_at") or datetime.now(timezone.utc).isoformat()),
            "client_order_id": client_id,
            "pair": symbol,
            "side": str(intent["side"]),
            "quantity": format(quantity, "f"),
            "cost_sek": format(_round_money(gross_sek), "f"),
            "fee_sek": format(_round_money(fee_sek), "f"),
            "realized_pnl_sek": (
                format(_round_money(realized), "f")
                if intent["side"] != "sell" or realized_is_known else None
            ),
            "realized_pnl_status": (
                "known" if intent["side"] != "sell" or realized_is_known
                else "unknown_estimated_acquisition_basis"
            ),
            "mode": "live_spot",
        })
        state["trades"] = trades[-500:]
    if exchange_cash_sek is not None:
        # Use actual post-fill EUR cash from Kraken, not a stale pre-order
        # snapshot or an estimate based on fee assumptions.
        state["cash_sek"] = format(_round_money(exchange_cash_sek), "f")
    state["applied_order_ids"] = list(applied | {client_id})[-500:]
    return state



def _apply_and_journal_intent_fill(
    state: dict[str, Any], intent: dict[str, Any], fx_rate: Decimal,
    exchange_cash_sek: Decimal | None = None,
) -> dict[str, Any]:
    """Apply a confirmed fill and durably journal its event before state acknowledgement."""
    updated_state = _apply_intent_fill(
        state, intent, fx_rate, exchange_cash_sek=exchange_cash_sek
    )
    client_id = str(intent.get("client_order_id") or "")
    latest_event = next((
        item for item in reversed(updated_state.get("trades") or [])
        if isinstance(item, dict) and item.get("client_order_id") == client_id
    ), None)
    if latest_event is not None:
        # A unique client_order_id makes retries safe after any later failure.
        record_trade_event(latest_event)
    return updated_state


def _recover_unapplied(
    state: dict[str, Any], revision: int, fx_rate: Decimal,
    exchange_cash_sek: Decimal | None = None,
) -> tuple[dict[str, Any], int, bool]:
    """Reconcile prior orders and apply their fills before considering new signals."""
    rows = list_unapplied_order_intents()
    if not rows:
        return state, revision, False
    changed = False
    for row in rows:
        client_id = str(row["client_order_id"])
        if row.get("status") == "prepared":
            from trading.live_store import update_order_intent
            update_order_intent(client_id, status="rejected", exchange_result={
                "reason": "prepared_intent_never_submitted"
            })
            row = get_order_intent(client_id) or row
        elif row.get("status") not in {"closed", "rejected"}:
            result = reconcile_order_intent(client_id)
            if result.get("status") not in {"closed", "rejected"}:
                # Keep the journaled order pending. The next scheduled tick
                # performs read-only reconciliation; no new order is allowed.
                return state, revision, "pending"
            row = get_order_intent(client_id) or row
        if client_id not in set(state.get("applied_order_ids") or []):
            state = _apply_and_journal_intent_fill(
                state, row, fx_rate, exchange_cash_sek=exchange_cash_sek
            )
            changed = True
        # Persist the ledger first. applied_order_ids makes recovery idempotent.
        if changed:
            revision = save_live_state(state, revision)
            changed = False
        mark_order_ledger_applied(client_id)
    return state, revision, True



def _run_monitor_only_tick(
    state: dict[str, Any], revision: int, now: datetime, reason: str
) -> dict[str, Any]:
    """Keep market/news surveillance alive without enabling or submitting orders."""
    worker = dict(state.get("worker") or {})
    worker.update({
        "last_tick_at": now.isoformat(),
        "status": "monitor_only",
        "monitor_only": True,
        "last_blocker": str(reason)[:160],
        "last_buying_enabled": False,
        "last_selling_enabled": False,
    })
    market_count = 0
    candidate_count = 0
    warnings: list[str] = []

    try:
        fx = fetch_eur_sek_rate()
        rate = _d(fx["rate"])
        worker["last_fx"] = fx
    except Exception as exc:
        rate = None
        warnings.append("fx:" + type(exc).__name__)

    try:
        positions = dict(state.get("positions") or {})
        market_data = scan_markets(
            quote="EUR",
            limit=MAX_LIVE_WATCHLIST,
            include_symbols=sorted(positions.keys()),
        )
        markets = list(market_data.get("markets") or [])
        market_count = len(markets)
        worker["last_markets_found"] = market_data.get("markets_found", market_count)
        worker["last_markets_scanned"] = market_count
        worker["last_market_scan_coverage"] = market_data.get(
            "markets_found", market_count
        )
        if rate is not None and markets:
            radar = rank_opportunities(
                markets,
                equity_sek=max(float(state.get("cash_sek") or "0"), 0.01),
                eur_sek=float(rate),
                limit=10,
            )
            candidates = list(radar.get("candidates") or [])[:10]
            candidate_count = len(candidates)
            worker["last_monitor_opportunities"] = candidates
            worker["last_monitor_opportunities_at"] = now.isoformat()
    except Exception as exc:
        warnings.append("markets:" + type(exc).__name__)

    # Evaluate exit signals for held positions using closed candles only.
    # This is surveillance: the monitor-only path never validates or submits orders.
    sell_signals = []
    positions = dict(state.get("positions") or {})
    previous_processed = dict(worker.get("processed_candles") or {})
    for symbol, position in positions.items():
        market = next(
            (row for row in markets if str(row.get("symbol") or "").upper() == str(symbol).upper()),
            None,
        )
        if not market:
            continue
        try:
            current_bid = _d(market.get("bid") or "0")
            if current_bid > ZERO:
                previous_peak = _d(position.get("peak_bid_eur") or current_bid)
                position["peak_bid_eur"] = format(max(previous_peak, current_bid), "f")
            history = fetch_ohlc_candles(
                str(symbol), interval=5, api_pair=market.get("api_pair"),
                min_order_qty=market.get("min_order_qty"),
                min_cost_eur=market.get("min_cost_quote"),
            )
            candles = history.get("candles") or []
            if len(candles) < 37:
                continue
            shadow_candles_by_symbol[symbol] = candles
            spread_pct = market.get("spread_pct")
            if spread_pct is None:
                bid = float(market.get("bid") or 0)
                ask = float(market.get("ask") or 0)
                spread_pct = (
                    ((ask - bid) / ((ask + bid) / 2.0) * 100.0)
                    if bid > 0 and ask >= bid else 0.20
                )
            try:
                spread_value = float(spread_pct)
                if not __import__("math").isfinite(spread_value) or spread_value > 5.0:
                    spread_value = 0.20
            except (TypeError, ValueError, OverflowError):
                spread_value = 0.20
            shadow_spread_by_symbol[symbol] = max(0.0, spread_value)
            cursor = int(previous_processed.get(str(symbol)) or 0)
            _, cross_down = _cross_signal(candles, after_timestamp=cursor)
            momentum_exit = _momentum_exit_signal(candles, after_timestamp=cursor)
            take_profit = False
            risk_exit = False
            if rate is not None:
                take_profit = should_take_profit_exit(
                    position,
                    bid_eur=float(market.get("bid") or 0),
                    eur_sek=float(rate),
                    fee_rate=float((state.get("risk") or {}).get("fee_rate") or 0.004),
                    now=now,
                    min_hold_minutes=15.0,
                    min_profit_sek=1.0,
                    min_profit_pct=0.004,
                    sell_price_buffer_pct=float(SELL_IOC_PRICE_BUFFER),
                    trend_weakening=bool(cross_down or momentum_exit),
                    trailing_drawdown_pct=profit_trailing_drawdown_pct(candles),
                )
                risk_exit = should_exit_on_confirmed_risk(
                    position,
                    bid_eur=float(market.get("bid") or 0),
                    eur_sek=float(rate),
                    fee_rate=float((state.get("risk") or {}).get("fee_rate") or 0.004),
                    momentum_confirmed=momentum_exit,
                    max_loss_pct=0.10,
                    sell_price_buffer_pct=float(SELL_IOC_PRICE_BUFFER),
                )
            if take_profit or risk_exit:
                reasons = [
                    name for name, active in (
                        ("net_profit_target", take_profit),
                        ("confirmed_deep_loss", risk_exit),
                    ) if active
                ]
                sell_signals.append({
                    "symbol": str(symbol),
                    "reasons": reasons,
                    "detected_at": now.isoformat(),
                    "execution": "blocked_by_emergency_stop",
                })
        except Exception as exc:
            warnings.append("position:" + type(exc).__name__)

    worker["last_monitor_positions_scanned"] = len(positions)
    worker["last_monitor_sell_signals"] = sell_signals
    worker["last_monitor_sell_signals_at"] = now.isoformat()

    try:
        news = build_news_radar(limit=30)
        worker["last_news_status"] = str(news.get("status") or "available")
        worker["last_news_headline_count"] = int(news.get("headline_count") or 0)
        worker["last_monitor_news_at"] = now.isoformat()
    except Exception as exc:
        warnings.append("news:" + type(exc).__name__)

    worker["last_monitor_warnings"] = warnings
    worker["last_monitor_error"] = "; ".join(warnings)[:200] if warnings else None
    worker["last_monitor_at"] = now.isoformat()
    state["positions"] = positions
    state["worker"] = worker
    next_revision = save_live_state(state, revision)
    status = "monitor_only_emergency_stopped" if state.get("emergency_stop") else "monitor_only_paused"
    return {
        "ok": True,
        "status": status,
        "live_enabled": False,
        "monitor_only": True,
        "markets_scanned": market_count,
        "opportunities_found": candidate_count,
        "orders_enabled": False,
        "buying_enabled": False,
        "selling_enabled": False,
        "withdrawals_enabled": False,
        "revision": next_revision,
    }




MOMENTUM_SHADOW_RESEARCH_INTERVAL_SECONDS = 3600
MAX_MOMENTUM_SHADOW_RESEARCH_PAIRS = 10


def _maybe_run_momentum_shadow_research(
    worker: dict[str, Any],
    entry_checks: list[dict[str, Any]],
    candles_by_symbol: dict[str, list[dict[str, Any]]],
    spread_by_symbol: dict[str, float],
    risk: dict[str, Any],
    now: datetime,
) -> dict[str, Any] | None:
    """Run a bounded paper-only comparison hourly; never touches order paths."""
    previous = worker.get("last_momentum_shadow_research")
    last_at = worker.get("last_momentum_shadow_research_at")
    previous_status = previous.get("status") if isinstance(previous, dict) else None
    has_research_inputs = any(
        row.get("symbol") in candles_by_symbol for row in entry_checks
    )
    # A previous no_candidates result may have been produced by the old
    # empty-candle wiring. Retry as soon as fresh candles are now available;
    # otherwise keep the normal hourly bound for completed/error research.
    retry_empty_research = previous_status == "no_candidates" and has_research_inputs
    if last_at and not retry_empty_research:
        try:
            last_time = datetime.fromisoformat(str(last_at).replace("Z", "+00:00"))
            if last_time.tzinfo is None:
                last_time = last_time.replace(tzinfo=timezone.utc)
            if (now - last_time).total_seconds() < MOMENTUM_SHADOW_RESEARCH_INTERVAL_SECONDS:
                return previous if isinstance(previous, dict) else None
        except (TypeError, ValueError, OverflowError):
            pass

    def candidate_rank(row: dict[str, Any]) -> tuple[int, float]:
        metrics = row.get("momentum_metrics") or {}
        try:
            momentum = float(metrics.get("momentum_12_pct") or 0)
        except (TypeError, ValueError, OverflowError):
            momentum = 0.0
        return (len(row.get("blockers") or []), -momentum)

    selected = sorted(
        [row for row in entry_checks if row.get("symbol") in candles_by_symbol],
        key=candidate_rank,
    )[:MAX_MOMENTUM_SHADOW_RESEARCH_PAIRS]
    fee_value = risk.get("fee_rate")
    slippage_value = risk.get("slippage_rate")
    fee_rate = float(0.01 if fee_value is None else fee_value)
    slippage_rate = float(0.0015 if slippage_value is None else slippage_value)
    # Compare the conservative configured fee with the fee observed in recent
    # Kraken fills. The 0.8% figure is research-only sensitivity, never a live
    # risk/configuration change; exchange fees can vary by account tier.
    observed_fee_sensitivity_rate = 0.008
    results = []
    for row in selected:
        symbol = str(row.get("symbol") or "").upper()
        candles = candles_by_symbol[symbol]
        spread = float(spread_by_symbol.get(symbol, 0.20))
        try:
            research = run_momentum_shadow_research(
                candles,
                spread_pct=spread,
                fee_rate=fee_rate,
                slippage_rate=slippage_rate,
            )
            observed_fee_sensitivity = run_momentum_shadow_research(
                candles,
                spread_pct=spread,
                fee_rate=observed_fee_sensitivity_rate,
                slippage_rate=slippage_rate,
            )
            results.append({
                "symbol": symbol,
                **research,
                "historical_fee_sensitivity": {
                    "fee_rate_per_side": observed_fee_sensitivity_rate,
                    "note": "Paper-only comparison using approximately 0.8% observed in recent Kraken fills; not an account fee guarantee.",
                    "variants": observed_fee_sensitivity.get("variants") or {},
                    "execution_enabled": False,
                    "orders_enabled": False,
                    "withdrawals_enabled": False,
                },
            })
        except Exception as exc:
            results.append({
                "symbol": symbol,
                "status": "error",
                "error": type(exc).__name__,
                "execution_enabled": False,
                "orders_enabled": False,
                "withdrawals_enabled": False,
                "historical_fee_sensitivity": {
                    "fee_rate_per_side": observed_fee_sensitivity_rate,
                    "execution_enabled": False,
                    "orders_enabled": False,
                    "withdrawals_enabled": False,
                },
            })

    summary = {
        "generated_at": now.isoformat(),
        "status": (
            "completed" if any(item.get("mode") == "paper_shadow_research_only" for item in results)
            else "error" if results else "no_candidates"
        ),
        "execution_enabled": False,
        "orders_enabled": False,
        "withdrawals_enabled": False,
        "pairs": results,
    }
    worker["last_momentum_shadow_research_at"] = now.isoformat()
    worker["last_momentum_shadow_research"] = summary
    return summary

def run_live_tick() -> dict[str, Any]:
    """Evaluate closed Kraken candles and execute at most one guarded Spot order."""
    state, revision = load_or_create_live_state()
    now = datetime.now(timezone.utc)
    worker = dict(state.get("worker") or {})
    worker["last_tick_at"] = now.isoformat()
    state["worker"] = worker

    # Clear the obsolete 2% daily-loss stop only when it is the exact legacy
    # reason. Manual emergency stops and unrelated execution failures remain.
    daily_loss_reason = "Dagens förlustgräns på 2 procent är nådd."
    legacy_stop_cleared = bool(
        state.get("emergency_stop") and state.get("stop_reason") == daily_loss_reason
    )
    if legacy_stop_cleared:
        state["enabled"] = True
        state["emergency_stop"] = False
        state["stop_reason"] = None
        worker = dict(state.get("worker") or {})
        worker.update({
            "status": "running",
            "last_error": None,
            "last_blocker": "legacy_daily_loss_stop_cleared",
        })
        state["worker"] = worker

    # The former daily-loss gate was removed. Clear its stale dashboard flags
    # at both the root and worker level, while retaining the 10% trade-risk
    # exit and all independent execution/emergency protections.
    legacy_flags_cleared = _clear_legacy_daily_loss_flags(state)
    risk_settings = dict(state.get("risk") or {})
    if "daily_loss_limit_pct" in risk_settings:
        risk_settings.pop("daily_loss_limit_pct", None)
        state["risk"] = risk_settings
        legacy_flags_cleared = True
    if legacy_flags_cleared or legacy_stop_cleared:
        revision = save_live_state(state, revision)

    # A regional asset restriction is market-specific, not an account-wide
    # permission failure. Recover only this exact Kraken error, remember the
    # restricted asset, and let the worker continue with other markets.
    restricted_after_stop = _restricted_asset_from_kraken_error(state.get("stop_reason"))
    if state.get("emergency_stop") and restricted_after_stop:
        region_restricted_assets = set(
            str(asset).upper()
            for asset in worker.get("region_restricted_assets", [])
        )
        region_restricted_assets.add(restricted_after_stop)
        state["enabled"] = True
        state["emergency_stop"] = False
        state["stop_reason"] = None
        worker.update({
            "status": "running",
            "last_error": None,
            "last_drawdown_buy_blocked": False,
            "last_buying_enabled": _buying_allowed(state),
            "last_selling_enabled": True,
            "sell_only_mode": not _buying_allowed(state),
            "last_blocker": f"kraken_region_restricted_asset_skipped:{restricted_after_stop}",
            "region_restricted_assets": sorted(region_restricted_assets),
            "last_region_restriction": {
                "asset": restricted_after_stop,
                "detected_at": now.isoformat(),
                "source": "recovered_from_market_specific_kraken_error",
            },
        })
        state["worker"] = worker
        revision = save_live_state(state, revision)

    # Only auto-clear the exact transient stop emitted by the previous
    # release for a non-final IOC response. Manual and unrelated stops remain.
    transient_order_stop = (
        bool(state.get("emergency_stop"))
        and state.get("stop_reason") == "Orderns slutstatus är inte bekräftad; ingen ny order skickas."
    )
    if transient_order_stop:
        state["emergency_stop"] = False
        state["stop_reason"] = None
        state["enabled"] = True
        worker.update({"status": "reconciling_previous_order", "last_error": None})
        state["worker"] = worker
        revision = save_live_state(state, revision)

    # Public Kraken market-data timeouts are transient availability failures,
    # not evidence of an unsafe account or an ambiguous order. Recover only this
    # exact error family and retry on the next scheduled tick; keep all order,
    # balance, authentication and journal safety stops fail-closed.
    transient_market_data_stop = (
        bool(state.get("emergency_stop"))
        and str(state.get("stop_reason") or "").startswith(
            "Kraken market data unavailable:"
        )
    )
    if transient_market_data_stop:
        previous_reason = str(state.get("stop_reason") or "")[:240]
        state["enabled"] = True
        state["emergency_stop"] = False
        state["stop_reason"] = None
        worker = dict(state.get("worker") or {})
        worker.update({
            "status": "retry_wait",
            "last_error": previous_reason,
            "last_blocker": "transient_kraken_market_data_unavailable",
            "last_transient_error_at": now.isoformat(),
        })
        state["worker"] = worker
        revision = save_live_state(state, revision)

    if state.get("emergency_stop") or not state.get("enabled"):
        reason = (
            "manual_emergency_stop_monitor_only"
            if state.get("emergency_stop") else "live_trading_paused_monitor_only"
        )
        return _run_monitor_only_tick(state, revision, now, reason)
    if os.getenv("TRADE_LIVE_ENABLED", "").strip().lower() != "true":
        return _run_monitor_only_tick(
            state, revision, now, "server_gate_disabled_monitor_only"
        )

    try:
        state, revision, lease_id = _acquire_lease(state, revision, now)
        if lease_id is None:
            return {
                "ok": True, "status": "already_running",
                "live_enabled": True, "orders_enabled": False,
                "withdrawals_enabled": False,
            }
        worker = dict(state.get("worker") or {})
        fx = fetch_eur_sek_rate()
        rate = _d(fx["rate"])
        preflight = run_read_only_preflight(rate)
        if not preflight.get("connected"):
            raise LiveWorkerError("Kraken-kontot klarade inte anslutningskontrollen.")
        # Open orders are handled per pair immediately before execution. An
        # unrelated order must not emergency-stop the whole portfolio worker.
        balances = get_account_balances()
        eur_balance = _d(balances.get("ZEUR", balances.get("EUR", "0")))
        # Kraken is the source of truth for spendable EUR cash. This lets
        # new deposits increase the trading budget automatically; the old
        # local 200 SEK seed is not a permanent cap.
        available_sek = _round_money(eur_balance * rate)
        state["cash_sek"] = format(available_sek, "f")

        pending_intents = list_unapplied_order_intents()
        pending_symbols = [
            str(row.get("pair_symbol") or "").upper()
            for row in pending_intents if row.get("pair_symbol")
        ]
        include_symbols = sorted(
            set((state.get("positions") or {}).keys()) | set(pending_symbols)
        )
        # Discover all Kraken-held assets against EUR pairs, not only the
        # top-volume list and not only positions already present in our ledger.
        held_asset_codes = [
            str(asset).upper() for asset, amount in balances.items()
            if _d(amount or "0") > ZERO and str(asset).upper() not in {"ZEUR", "EUR"}
        ]
        markets_result = scan_markets(
            quote="EUR", limit=100, include_symbols=include_symbols,
            include_assets=held_asset_codes, include_all=True,
        )
        markets = markets_result.get("markets") or []
        by_symbol = {str(row.get("symbol", "")).upper(): row for row in markets}
        positions = dict(state.get("positions") or {})
        # Kraken is authoritative for whether an asset is still held. Remove
        # stale local positions only on an explicit zero balance, and preserve
        # symbols with an unapplied order so the journal can reconcile first.
        positions, removed_holdings = _remove_positions_absent_from_exchange(
            positions, balances, pending_symbols
        )
        # Reconcile untracked Kraken balances into the live watchlist. Their
        # acquisition cost is unknown, so use the current mark as a neutral
        # estimated basis and label it explicitly; never invent historical P/L.
        imported_holdings = []
        for row in markets:
            symbol = str(row.get("symbol", "")).upper()
            base_asset = str(row.get("base_asset") or "").upper()
            if not symbol or not base_asset or symbol in positions:
                continue
            actual_quantity = _d(balances.get(base_asset, "0"))
            last_price = _d(row.get("last") or "0")
            if actual_quantity <= ZERO or last_price <= ZERO:
                continue
            estimated_basis = last_price * rate
            positions[symbol] = {
                "quantity": format(actual_quantity, "f"),
                "cost_basis_sek": format(estimated_basis, "f"),
                "base_asset": base_asset,
                "opened_at": now.isoformat(),
                "basis_estimated": True,
                "reconciled_from_kraken_balance": True,
            }
            imported_holdings.append(symbol)
        # Legacy positions without a reliable acquisition timestamp receive a
        # conservative 15-minute grace period from first observation.
        for position in positions.values():
            if isinstance(position, dict) and not position.get("opened_at"):
                position["opened_at"] = now.isoformat()
        state["positions"] = positions
        if imported_holdings or removed_holdings:
            worker = dict(state.get("worker") or {})
            worker["last_exchange_reconciliation"] = {
                "timestamp": now.isoformat(),
                "imported_symbols": sorted(imported_holdings),
                "removed_zero_balance_symbols": removed_holdings,
                "basis": "estimated_at_first_reconciliation_mark",
                "external_realized_pnl": "unknown_not_added_to_ledger",
            }
            state["worker"] = worker
        marks, missing_eur_markets, unpriced_positions = _build_position_marks(
            positions, by_symbol, balances, rate
        )
        if missing_eur_markets:
            worker = dict(state.get("worker") or {})
            worker["last_missing_eur_markets"] = missing_eur_markets
            worker["last_unpriced_positions"] = unpriced_positions
            worker["last_market_data_fallback_at"] = now.isoformat()
            worker["last_blocker"] = (
                "held_positions_missing_eur_market"
                if not unpriced_positions
                else "held_positions_without_reliable_market_price"
            )
            state["worker"] = worker
        # Reconcile confirmed exchange fills before applying portfolio risk
        # checks. Otherwise a stale empty ledger can look like a huge drawdown.
        state, revision, recovered = _recover_unapplied(
            state, revision, rate, exchange_cash_sek=available_sek
        )
        if recovered:
            state = _clear_lease(state)
            worker = dict(state.get("worker") or {})
            pending = recovered == "pending"
            worker.update({
                "status": "awaiting_order_reconciliation" if pending else "reconciled_previous_order",
                "last_success_at": now.isoformat(),
                "last_error": None,
                "last_fx": fx,
            })
            state["worker"] = worker
            revision = save_live_state(state, revision)
            return {
                "ok": True,
                "status": "awaiting_order_reconciliation" if pending else "reconciled_previous_order",
                "live_enabled": bool(state.get("enabled")),
                "actions": [], "revision": revision,
                "orders_enabled": False, "withdrawals_enabled": False,
            }
        positions = dict(state.get("positions") or {})
        position_slot_summary = _position_slot_counts(
            positions, by_symbol, pending_symbols
        )
        equity = available_sek + sum(
            _d(item["quantity"]) * marks[symbol]
            for symbol, item in positions.items() if symbol in marks
        )
        if equity <= ZERO:
            raise LiveWorkerError("Liveportföljens värde är ogiltigt.")
        day_key = now.date().isoformat()
        if state.get("day_key") != day_key:
            state["day_key"] = day_key
            state["day_start_equity_sek"] = format(_round_money(equity), "f")
        peak = max(_d(state.get("peak_equity_sek") or "200"), equity)
        state["peak_equity_sek"] = format(_round_money(peak), "f")
        # A drawdown must not freeze portfolio rotation. The worker may still
        # buy a qualified replacement asset with available cash, but the
        # existing equity-based exposure ceiling below prevents it from
        # increasing total invested exposure beyond current portfolio equity.
        drawdown_pct = max(ZERO, (peak - equity) / peak) if peak > ZERO else ZERO
        drawdown_buy_blocked = False
        risk = state["risk"]
        # Dynamic ceiling: all current EUR cash plus live positions, bounded
        # by the actual marked live portfolio equity rather than a fixed seed.
        exposure = sum(
            _d(item["quantity"]) * marks[symbol]
            for symbol, item in positions.items() if symbol in marks
        )
        eligible = []
        market_minimums_eur: list[Decimal] = []
        # Only sellable holdings reserve a live position slot or force
        # permanent scan priority. Dust stays in the ledger so a later buy
        # can merge into the same combined position.
        position_symbols = {
            str(symbol).upper()
            for symbol, position in positions.items()
            if _position_is_tradeable(position, by_symbol.get(str(symbol).upper())) is not False
        }
        active_positions = {
            symbol: position for symbol, position in positions.items()
            if str(symbol).upper() in position_symbols
        }
        region_restricted_assets = set(
            str(asset).upper()
            for asset in worker.get("region_restricted_assets", [])
        )
        for row in markets:
            try:
                ask, bid = _d(row["ask"]), _d(row["bid"])
                spread = _d(row["spread_pct"])
                turnover = _d(row["volume_24h_quote_est"])
                min_qty = _d(row.get("min_order_qty") or 0)
                min_cost = _d(row.get("min_cost_quote") or 0)
            except (KeyError, ValueError, TypeError):
                continue
            if ask <= ZERO or bid <= ZERO or ask < bid:
                continue
            held_position = str(row.get("symbol", "")).upper() in position_symbols
            base_asset = str(
                row.get("base_asset")
                or str(row.get("symbol", "")).split("/", 1)[0]
            ).upper()
            if base_asset in region_restricted_assets and not held_position:
                continue
            # Held positions stay under candle surveillance even when their
            # spread/turnover is poor. A wide spread blocks execution below,
            # not monitoring, so exits are not silently starved.
            if not _market_is_monitorable(spread, turnover, held_position):
                continue
            minimum_eur = max(min_cost, min_qty * ask)
            if minimum_eur > ZERO:
                market_minimums_eur.append(minimum_eur)
            # Existing holdings remain eligible for exit signals regardless
            # of the available EUR cash or new-buy exchange minimum.
            eligible.append(row)
        minimum_buy_budget_eur = _minimum_buy_budget_eur(
            eligible,
            position_symbols,
            fee_rate=_d(risk.get("fee_rate") or "0.004"),
            slippage_rate=_d(risk.get("slippage_rate") or "0.0015"),
        )
        cash_buy_blocked = (
            minimum_buy_budget_eur is not None
            and eur_balance < minimum_buy_budget_eur
        )
        radar = rank_opportunities(
            eligible, equity_sek=max(float(available_sek), 0.01),
            eur_sek=float(rate), limit=max(1, len(eligible)),
        ) if eligible else {"candidates": []}
        # Refresh free public headlines on every five-minute tick. News can
        # reprioritize the watchlist and veto a new buy on a fresh negative
        # catalyst, but it can never create a buy signal or block an exit.
        news = build_news_radar(limit=50)
        news_by_symbol = build_news_symbol_map(news.get("headlines") or [])
        radar_scores = {
            row["symbol"]: float(row["score"]) + news_priority_adjustment(
                news_by_symbol.get(str(row["symbol"]).upper().split("/", 1)[0], [])
            )
            for row in radar["candidates"]
        }
        eligible.sort(key=lambda row: (
            -radar_scores.get(str(row.get("symbol", "")).upper(), 0.0),
            float(row.get("spread_pct") or 99),
            -float(row.get("volume_24h_quote_est") or 0),
        ))
        market_scan_at = dict(worker.get("market_scan_at") or {})
        watch, next_cursor = _select_watchlist(
            eligible, active_positions, int(worker.get("watchlist_cursor") or 0),
            last_scan_at=market_scan_at,
            limit=MAX_LIVE_WATCHLIST,
            priority_count=LIVE_PRIORITY_MARKETS,
        )
        processed = dict(worker.get("processed_candles") or {})
        evaluated = 0
        markets_scanned = 0
        actions: list[dict[str, Any]] = []
        exit_checks: list[dict[str, Any]] = []
        entry_checks: list[dict[str, Any]] = []
        shadow_candles_by_symbol: dict[str, list[dict[str, Any]]] = {}
        shadow_spread_by_symbol: dict[str, float] = {}
        order_sent = False

        # Existing holdings are checked first for exits; then the highest
        # radar-ranked markets. Unscanned/old markets stay at the front of the
        # coverage queue on the next tick if an order ends this pass early.
        for symbol in sorted(
            watch,
            key=lambda candidate: (
                0 if candidate in positions else 1,
                -radar_scores.get(candidate, 0.0),
                candidate,
            ),
        ):
            if order_sent:
                break
            market = by_symbol.get(symbol)
            if not market:
                continue
            history = fetch_ohlc_candles(
                symbol, interval=5, api_pair=market.get("api_pair"),
                min_order_qty=market.get("min_order_qty"),
                min_cost_eur=market.get("min_cost_quote"),
            )
            markets_scanned += 1
            market_scan_at[symbol] = now.isoformat()
            candles = history.get("candles") or []
            if len(candles) < 37:
                continue
            # Feed every freshly fetched market history into paper-only strategy
            # research independently of the live entry signal. Without this,
            # the shadow selector has no candle data and always reports no_candidates.
            shadow_candles_by_symbol[symbol] = candles
            shadow_spread = market.get("spread_pct")
            try:
                shadow_spread_value = float(shadow_spread)
                if (
                    not __import__("math").isfinite(shadow_spread_value)
                    or shadow_spread_value > 5.0
                ):
                    shadow_spread_value = 0.20
            except (TypeError, ValueError, OverflowError):
                shadow_spread_value = 0.20
            shadow_spread_by_symbol[symbol] = max(0.0, shadow_spread_value)
            position = positions.get(symbol)
            active_position = bool(position) and symbol in position_symbols
            if active_position:
                current_bid = _d(market.get("bid") or "0")
                if current_bid > ZERO:
                    previous_peak = _d(position.get("peak_bid_eur") or current_bid)
                    position["peak_bid_eur"] = format(max(previous_peak, current_bid), "f")
            candle_time = int(candles[-1]["timestamp"])
            last_processed = int(processed.get(symbol) or 0)
            if last_processed >= candle_time:
                continue
            processed[symbol] = candle_time
            evaluated += 1
            cross_up, cross_down = _cross_signal(
                candles, after_timestamp=last_processed
            )
            momentum_exit = _momentum_exit_signal(
                candles, after_timestamp=last_processed
            )
            # Profit is a floor, not an automatic trigger: let positive momentum run.
            # Exit only when a closed-candle bearish crossover or momentum reversal
            # confirms that the move is weakening.
            take_profit_exit = active_position and should_take_profit_exit(
                position,
                bid_eur=float(market.get("bid") or 0),
                eur_sek=float(rate),
                fee_rate=float(risk.get("fee_rate") or 0.004),
                now=now,
                min_hold_minutes=15.0,
                min_profit_sek=1.0,
                min_profit_pct=0.004,
                sell_price_buffer_pct=float(SELL_IOC_PRICE_BUFFER),
                trend_weakening=bool(cross_down or momentum_exit),
                trailing_drawdown_pct=profit_trailing_drawdown_pct(candles),
            )
            risk_exit = active_position and should_exit_on_confirmed_risk(
                position,
                bid_eur=float(market.get("bid") or 0),
                eur_sek=float(rate),
                fee_rate=float(risk.get("fee_rate") or 0.004),
                momentum_confirmed=momentum_exit,
                max_loss_pct=0.10,
                sell_price_buffer_pct=float(SELL_IOC_PRICE_BUFFER),
            )
            if active_position:
                exit_checks.append(_position_exit_diagnostic(
                    position, market,
                    eur_sek=rate,
                    fee_rate=_d(risk.get("fee_rate") or "0.004"),
                    now=now,
                    cross_down=cross_down,
                    momentum_exit=momentum_exit,
                    take_profit_exit=take_profit_exit,
                    risk_exit=risk_exit,
                ))
            momentum_entry = (
                not active_position and _momentum_entry_signal(
                    candles, after_timestamp=last_processed
                )
            )
            momentum_diagnostics = (
                _momentum_entry_diagnostics(
                    candles, after_timestamp=last_processed
                )
                if not active_position else {}
            )
            cost_edge = not active_position and _live_entry_has_cost_edge(candles)
            if not active_position:
                closes = []
                for candle in candles:
                    try:
                        close = float(candle["close"])
                        if close > 0 and __import__("math").isfinite(close):
                            closes.append(close)
                    except (KeyError, TypeError, ValueError, OverflowError):
                        continue
                hourly_momentum_pct = (
                    round(((closes[-1] / closes[-13]) - 1.0) * 100.0, 3)
                    if len(closes) >= 13 else None
                )
                momentum_blockers = list(momentum_diagnostics.get("reasons") or [])
                cost_edge_blocker = None
                if not cost_edge:
                    cost_edge_blocker = (
                        "hourly_momentum_unavailable"
                        if hourly_momentum_pct is None
                        else "hourly_momentum_below_required_pct"
                        if hourly_momentum_pct < MIN_LIVE_HOURLY_MOMENTUM_PCT
                        else "hourly_cost_edge_check_failed"
                    )
                blockers = momentum_blockers + (
                    [cost_edge_blocker] if cost_edge_blocker else []
                )
                entry_checks.append({
                    "symbol": symbol,
                    "momentum_signal": bool(momentum_entry),
                    "cost_edge": bool(cost_edge),
                    "hourly_momentum_pct": hourly_momentum_pct,
                    "required_hourly_momentum_pct": MIN_LIVE_HOURLY_MOMENTUM_PCT,
                    "momentum_blockers": momentum_blockers,
                    "momentum_metrics": momentum_diagnostics.get("metrics") or {},
                    "blockers": blockers,
                    "result": (
                        "entry_signal_ready" if momentum_entry and cost_edge
                        else "waiting_for_cost_edge" if momentum_entry
                        else "waiting_for_momentum_confirmation"
                    ),
                })
            side = (
                "sell" if active_position and (take_profit_exit or risk_exit)
                else "buy" if momentum_entry and cost_edge
                else None
            )
            if side is None:
                continue
            if side == "buy" and _loss_reentry_cooldown_active(state, symbol, now):
                actions.append({
                    "symbol": symbol, "side": "buy",
                    "result": "buy_blocked_recent_realized_loss_cooldown",
                })
                continue
            # Hard worker-side guard: no buy signal can reach order submission in sell-only mode.
            if side == "buy" and not _buying_allowed(state):
                actions.append({"symbol": symbol, "side": "buy", "result": "buy_blocked_sell_only_mode"})
                continue
            if side == "buy" and unpriced_positions:
                actions.append({
                    "symbol": symbol,
                    "side": "buy",
                    "result": "buy_blocked_unpriced_held_positions",
                    "unpriced_positions": unpriced_positions,
                })
                continue
            if side == "buy" and cash_buy_blocked:
                actions.append({
                    "symbol": symbol,
                    "side": "buy",
                    "result": "buy_blocked_insufficient_eur_for_exchange_minimum",
                    "available_eur": format(eur_balance, "f"),
                    "minimum_required_eur": format(minimum_buy_budget_eur, "f"),
                })
                continue
            base_asset = str(
                market.get("base_asset")
                or symbol.split("/", 1)[0]
            ).upper()
            if base_asset in region_restricted_assets:
                actions.append({
                    "symbol": symbol,
                    "side": side,
                    "result": "market_blocked_by_kraken_region",
                    "detail": "Kraken tillåter inte handel med den här tillgången för kontots region.",
                })
                continue
            if side == "buy" and has_fresh_negative_news(
                news_by_symbol.get(symbol.upper().split("/", 1)[0], [])
            ):
                actions.append({
                    "symbol": symbol,
                    "result": "buy_blocked_fresh_negative_news",
                    "detail": "Nyhetsradarn hittade en färsk negativ händelse; befintliga innehav får fortfarande säljsignaler.",
                })
                continue

            pair = str(market.get("api_pair") or "").upper()
            if not pair or not pair.isalnum():
                raise LiveWorkerError("Kraken saknar giltig API-paridentifierare.")
            base_asset = str(market.get("base_asset") or "")
            if side == "buy":
                if position_slot_summary["active_position_count"] >= MAX_OPEN_POSITIONS:
                    actions.append({
                        "symbol": symbol,
                        "result": "max_positions",
                        **position_slot_summary,
                    })
                    continue
                remaining_cap = max(ZERO, equity - exposure)
                spend_budget = min(available_sek, remaining_cap)
                fee_rate = _d(risk["fee_rate"])
                slippage = _d(risk["slippage_rate"])
                ask = _d(market["ask"])
                price_decimals = int(market.get("price_decimals") or 8)
                # A buy limit exactly at the sampled ask can become
                # non-marketable before Kraken receives it. Move the IOC
                # limit through the ask by a strict 0.5% collar; the buffered
                # limit is also used for sizing so fees and price concession
                # stay inside the available-cash calculation.
                executable_ask = ask * (Decimal("1") + BUY_IOC_PRICE_BUFFER)
                limit_price = executable_ask.quantize(
                    Decimal(1).scaleb(-price_decimals), rounding=ROUND_UP
                )
                raw_qty = spend_budget / (
                    limit_price * rate * (Decimal("1") + fee_rate + slippage)
                )
                lot_decimals = int(market.get("lot_decimals") or 8)
                qty = _minimum_aware_buy_quantity(
                    raw_qty, limit_price, market,
                    lot_decimals=lot_decimals,
                    spend_budget_sek=spend_budget,
                    eur_sek=rate,
                    fee_rate=fee_rate,
                    slippage_rate=slippage,
                )
                if _below_exchange_minimum(qty, limit_price, market):
                    actions.append({"symbol": symbol, "side": side, "result": "below_exchange_minimum"})
                    continue
            else:
                qty = _d(position["quantity"])
                actual_asset_balance = _d(balances.get(base_asset, "0"))
                if not base_asset or actual_asset_balance <= ZERO:
                    actions.append({
                        "symbol": symbol,
                        "result": "position_balance_unavailable",
                        "detail": "Innehavets fria Kraken-saldo kunde inte verifieras; positionen lämnas orörd.",
                    })
                    continue
                if actual_asset_balance != qty:
                    ledger_quantity_before = qty
                    if actual_asset_balance < qty:
                        shortfall_ratio = (qty - actual_asset_balance) / qty
                        legacy_base_fee = Decimal("0.008")
                        total_cost_basis = qty * _d(position["cost_basis_sek"])
                        if abs(shortfall_ratio - legacy_base_fee) <= Decimal("0.0001"):
                            reconciliation_reason = "legacy_0.8pct_base_asset_fee"
                        else:
                            reconciliation_reason = "kraken_balance_below_ledger"
                        # Preserve the position's total recorded cost basis
                        # while capping quantity to Kraken's verified balance.
                        reconciled_basis = total_cost_basis / actual_asset_balance
                        position = {
                            **position,
                            "quantity": format(actual_asset_balance, "f"),
                            "cost_basis_sek": format(reconciled_basis, "f"),
                        }
                    else:
                        # Extra exchange units have no verified acquisition
                        # history. Blend in the current mark as an explicitly
                        # estimated basis so realized P/L is never fabricated.
                        old_basis = _d(position["cost_basis_sek"])
                        extra_quantity = actual_asset_balance - qty
                        estimated_extra_basis = _d(market.get("last") or "0") * rate
                        blended_basis = (
                            qty * old_basis + extra_quantity * estimated_extra_basis
                        ) / actual_asset_balance
                        position = {
                            **position,
                            "quantity": format(actual_asset_balance, "f"),
                            "cost_basis_sek": format(blended_basis, "f"),
                            "basis_estimated": True,
                            "reconciled_from_kraken_balance": True,
                        }
                        reconciliation_reason = "kraken_balance_above_ledger_estimated_basis"
                    positions[symbol] = position
                    state["positions"] = positions
                    worker["last_balance_reconciliation"] = {
                        "symbol": symbol,
                        "reason": reconciliation_reason,
                        "ledger_quantity_before": format(ledger_quantity_before, "f"),
                        "exchange_available": format(actual_asset_balance, "f"),
                    }
                    qty = actual_asset_balance
                bid = _d(market["bid"])
                price_decimals = int(market.get("price_decimals") or 8)
                # A limit at the snapshot bid can become non-marketable
                # before Kraken receives it. IOC then cancels almost the
                # entire position (as seen on ALGO/EUR). Price the limit
                # through the bid by a bounded collar; IOC still cancels any
                # unfilled remainder immediately and never leaves stale orders.
                executable_bid = bid * (Decimal("1") - SELL_IOC_PRICE_BUFFER)
                limit_price = executable_bid.quantize(
                    Decimal(1).scaleb(-price_decimals), rounding=ROUND_DOWN
                )
                if limit_price <= ZERO:
                    actions.append({"symbol": symbol, "result": "invalid_sell_limit_price"})
                    continue
                lot_decimals = int(market.get("lot_decimals") or 8)
                qty = qty.quantize(Decimal(1).scaleb(-lot_decimals), rounding=ROUND_DOWN)
                if not _sell_spread_allowed(spread, profitable_exit=take_profit_exit):
                    actions.append({
                        "symbol": symbol, "side": side,
                        "result": "sell_waiting_for_better_spread",
                        "spread_pct": format(spread, "f"),
                        "max_sell_spread_pct": format(MAX_SELL_SPREAD_PCT, "f"),
                    })
                    continue
                if _below_exchange_minimum(qty, limit_price, market):
                    blocker = _sell_minimum_blocker(qty, limit_price, market)
                    residuals = [
                        row for row in list(worker.get("untradeable_residuals") or [])
                        if str(row.get("symbol") or "") != str(symbol)
                    ]
                    residuals.append({
                        "symbol": str(symbol),
                        "base_asset": str(position.get("base_asset") or ""),
                        "status": "locked_residual",
                        "reason_code": "sell_below_exchange_minimum",
                        "reason": blocker["reason"],
                        "quantity": blocker["quantity"],
                        "estimated_value_eur": blocker["estimated_value_eur"],
                        "minimum_quantity": blocker["minimum_quantity"],
                        "minimum_value_eur": blocker["minimum_value_eur"],
                        "detected_at": now.isoformat(),
                    })
                    worker["untradeable_residuals"] = residuals[-50:]
                    actions.append({
                        "symbol": symbol, "side": side,
                        "result": "sell_below_exchange_minimum",
                        **blocker,
                    })
                    continue

            # Persist the candle cursor before placing any order. If the
            # process crashes after a fill, this signal cannot fire twice.
            worker["processed_candles"] = dict(list(processed.items())[-100:])
            worker["market_scan_at"] = dict(list(market_scan_at.items())[-150:])
            worker["watchlist_cursor"] = next_cursor
            state["positions"] = positions
            state["worker"] = worker
            revision = save_live_state(state, revision)
            current_open_orders = get_open_orders()
            if _open_order_matches_pair(current_open_orders, pair, symbol):
                actions.append({
                    "symbol": symbol, "side": side,
                    "result": "pair_has_open_order_waiting_reconciliation",
                })
                continue
            try:
                validation = validate_limit_order(
                    pair=pair, side=side, volume=qty, price=limit_price
                )
            except KrakenPrivateAPIError as exc:
                restricted_asset = _restricted_asset_from_kraken_error(exc)
                if not restricted_asset:
                    raise
                region_restricted_assets.add(restricted_asset)
                worker["region_restricted_assets"] = sorted(region_restricted_assets)
                worker["last_region_restriction"] = {
                    "asset": restricted_asset,
                    "symbol": symbol,
                    "side": side,
                    "detected_at": now.isoformat(),
                    "source": "kraken_order_validation",
                }
                state["worker"] = worker
                revision = save_live_state(state, revision)
                actions.append({
                    "symbol": symbol,
                    "side": side,
                    "result": "market_blocked_by_kraken_region",
                    "detail": "Kraken begränsar den här tillgången i kontots region; övriga marknader fortsätter.",
                })
                continue
            if not validation.get("validated"):
                raise LiveWorkerError("Kraken godkände inte ordervalideringen.")
            result = execute_journaled_limit_order(
                pair=pair, side=side, volume=qty, price=limit_price,
                pair_symbol=symbol, base_asset=base_asset,
            )
            if result.get("status") != "closed":
                # Keep the durable intent pending and stop this tick without
                # latching emergency_stop. Later ticks only reconcile it.
                state = _clear_lease(state)
                worker = dict(state.get("worker") or {})
                worker.update({
                    "status": "awaiting_order_reconciliation",
                    "last_error": None,
                    "last_order_reconciliation": "pending",
                })
                state["worker"] = worker
                revision = save_live_state(state, revision)
                return {
                    "ok": True, "status": "awaiting_order_reconciliation",
                    "live_enabled": True, "actions": actions,
                    "revision": revision, "orders_enabled": False,
                    "buying_enabled": False, "selling_enabled": False,
                    "withdrawals_enabled": False,
                }
            client_id = str(result["client_order_id"])
            intent = get_order_intent(client_id)
            if not intent:
                raise LiveWorkerError("Ordern saknas i livejournalen efter Kraken-svar.")
            # Refresh spendable cash after the confirmed fill. Kraken's
            # actual fee tier may differ from the estimate used for sizing.
            post_trade_balances = get_account_balances()
            post_trade_eur = _d(
                post_trade_balances.get("ZEUR", post_trade_balances.get("EUR", "0"))
            )
            post_trade_cash_sek = _round_money(post_trade_eur * rate)
            # Market metadata was journaled before Kraken received the order.
            state = _apply_and_journal_intent_fill(
                state, intent, rate, exchange_cash_sek=post_trade_cash_sek
            )
            revision = save_live_state(state, revision)
            mark_order_ledger_applied(client_id)
            actions.append({
                "symbol": symbol, "side": "live_" + side,
                "filled_quantity": result.get("vol_exec", "0"),
                "order_id": client_id,
                **({
                    "reason": "15m_net_profit_target"
                    if side == "sell" and take_profit_exit
                    else "confirmed_deep_loss_exit"
                } if side == "sell" else {}),
            })
            order_sent = True

        state = _clear_lease(state)
        worker = dict(state.get("worker") or {})
        minimum_order_eur = min(market_minimums_eur) if market_minimums_eur else None
        if order_sent:
            last_blocker = None
        elif not eligible and minimum_order_eur is not None and eur_balance < minimum_order_eur:
            last_blocker = "insufficient_eur_for_exchange_minimum"
        elif not eligible:
            last_blocker = "no_markets_pass_spread_and_liquidity_filters"
        elif evaluated == 0:
            last_blocker = "waiting_for_new_closed_candles"
        elif any(
            row.get("result") in {"position_balance_mismatch", "position_balance_unavailable"}
            for row in actions
        ):
            last_blocker = "position_balance_reconciliation_required"
        elif any(row.get("result") == "market_blocked_by_kraken_region" for row in actions):
            last_blocker = "kraken_region_restricted_assets_skipped"
        elif cash_buy_blocked and any(
            row.get("result") == "buy_blocked_insufficient_eur_for_exchange_minimum"
            for row in actions
        ):
            last_blocker = "insufficient_eur_for_exchange_minimum_sell_only"
        elif actions:
            last_blocker = "signal_blocked_by_position_or_exchange_minimum"
        else:
            last_blocker = "no_entry_or_exit_signal_on_latest_closed_candles"
        entry_blocker_counts: dict[str, int] = {}
        for row in entry_checks:
            for blocker in row.get("blockers") or []:
                entry_blocker_counts[blocker] = entry_blocker_counts.get(blocker, 0) + 1
        shadow_research = _maybe_run_momentum_shadow_research(
            worker, entry_checks, shadow_candles_by_symbol,
            shadow_spread_by_symbol, risk, now,
        )
        worker.update({
            "status": "running",
            "monitor_only": False,
            "last_success_at": now.isoformat(),
            "last_error": None,
            "last_fx": fx,
            "last_markets_found": len(markets),
            "last_candle_interval_minutes": 5,
            "last_news_status": news.get("status", "unavailable"),
            "last_news_headline_count": int(news.get("headline_count") or 0),
            "last_news_feeds": news.get("feeds") or [],
            "last_markets_eligible": len(eligible),
            "last_markets_scanned": markets_scanned,
            "last_market_scan_coverage": len(market_scan_at),
            "last_watchlist_fast_lane": LIVE_PRIORITY_MARKETS,
            "last_candles_evaluated": evaluated,
            "last_budget_available_eur": format(eur_balance, "f"),
            "last_minimum_order_eur": format(minimum_order_eur, "f") if minimum_order_eur is not None else None,
            "last_minimum_order_sek": format(_round_money(minimum_order_eur * rate), "f") if minimum_order_eur is not None else None,
            "last_blocker": last_blocker,
            "watchlist_cursor": next_cursor,
            "processed_candles": dict(list(processed.items())[-100:]),
            "market_scan_at": dict(list(market_scan_at.items())[-150:]),
            "last_actions": actions[-MAX_WATCHLIST:],
            "last_entry_checks": entry_checks[-MAX_LIVE_WATCHLIST:],
            "last_entry_blocker_counts": entry_blocker_counts,
            "last_momentum_shadow_research": shadow_research,
            "last_momentum_shadow_research_at": worker.get("last_momentum_shadow_research_at"),
            "last_entry_checks_count": len(entry_checks),
            "last_entry_signal_ready_count": sum(
                1 for row in entry_checks if row.get("result") == "entry_signal_ready"
            ),
            "last_entry_waiting_for_cost_edge_count": sum(
                1 for row in entry_checks if row.get("result") == "waiting_for_cost_edge"
            ),
            "last_entry_waiting_for_momentum_count": sum(
                1 for row in entry_checks if row.get("result") == "waiting_for_momentum_confirmation"
            ),
            "last_position_exit_checks": exit_checks[-MAX_OPEN_POSITIONS:],
            "last_position_exit_checks_at": now.isoformat() if exit_checks else worker.get("last_position_exit_checks_at"),
            "last_equity_sek": format(_round_money(equity), "f"),
            "last_drawdown_buy_blocked": False,
            "last_drawdown_pct": format(drawdown_pct * Decimal("100"), "f"),
            "last_buying_enabled": _buying_allowed(state) and not cash_buy_blocked,
            "last_selling_enabled": True,
            "sell_only_mode": (not _buying_allowed(state)) or cash_buy_blocked,
            "last_cash_buy_blocked": cash_buy_blocked,
            "last_minimum_buy_budget_eur": (
                format(minimum_buy_budget_eur, "f")
                if minimum_buy_budget_eur is not None else None
            ),
            "last_exchange_holdings_reconciled": sorted(imported_holdings),
            "last_position_slot_summary": position_slot_summary,
            "region_restricted_assets": sorted(region_restricted_assets),
        })
        if not order_sent:
            state["positions"] = positions
        state["worker"] = worker
        revision = save_live_state(state, revision)
        return {
            "ok": True, "status": "running", "live_enabled": True,
            "markets_found": len(markets), "markets_eligible": len(eligible),
            "markets_scanned": markets_scanned,
            "candles_evaluated": evaluated, "actions": actions,
            # Read-only diagnostics: expose held-position exit blockers and
            # scan coverage to the scheduler log without changing execution.
            "position_exit_checks": exit_checks[-MAX_OPEN_POSITIONS:],
            "market_scan_coverage": len(market_scan_at),
            "watchlist_fast_lane": LIVE_PRIORITY_MARKETS,
            "minimum_order_eur": format(minimum_order_eur, "f") if minimum_order_eur is not None else None,
            "minimum_buy_budget_eur": (
                format(minimum_buy_budget_eur, "f")
                if minimum_buy_budget_eur is not None else None
            ),
            "budget_available_eur": format(eur_balance, "f"),
            "last_blocker": last_blocker,
            # Read-only entry diagnostics make scheduler output explain why
            # the live worker is waiting, without changing trading decisions.
            "position_slots": position_slot_summary,
            "momentum_shadow_research": shadow_research,
            "entry_checks": {
                "evaluated": len(entry_checks),
                "signal_ready": sum(1 for row in entry_checks if row.get("result") == "entry_signal_ready"),
                "waiting_for_cost_edge": sum(1 for row in entry_checks if row.get("result") == "waiting_for_cost_edge"),
                "waiting_for_momentum_confirmation": sum(1 for row in entry_checks if row.get("result") == "waiting_for_momentum_confirmation"),
                "blocker_counts": entry_blocker_counts,
            },
            "revision": revision, "orders_enabled": True,
            "trading_mode": (
                "live_spot_sell_only"
                if (not _buying_allowed(state)) or cash_buy_blocked
                else "live_spot"
            ),
            "buying_enabled": _buying_allowed(state) and not cash_buy_blocked,
            "selling_enabled": True,
            "sell_only_mode": (not _buying_allowed(state)) or cash_buy_blocked,
            "withdrawals_enabled": False,
        }
    except StrategyDataError as exc:
        # FX data is required for safe EUR/SEK accounting, but a feed outage
        # must not latch the account in emergency_stop. No order is sent here.
        reason = str(exc)[:240]
        try:
            state = _clear_lease(state)
            worker = dict(state.get("worker") or {})
            worker.update({
                "status": "retry_wait",
                "last_error": reason,
                "last_blocker": "transient_eur_sek_data_unavailable",
                "last_transient_error_at": datetime.now(timezone.utc).isoformat(),
                "last_tick_at": datetime.now(timezone.utc).isoformat(),
            })
            state["worker"] = worker
            revision = save_live_state(state, revision)
            return {
                "ok": False, "status": "retry_wait", "reason": reason,
                "revision": revision, "live_enabled": bool(state.get("enabled")),
                "orders_enabled": False, "buying_enabled": False,
                "selling_enabled": False, "withdrawals_enabled": False,
            }
        except LiveStoreError:
            return {
                "ok": False, "status": "journal_unavailable",
                "reason": "Livejournalen kunde inte uppdateras; ingen ny order får skickas.",
                "live_enabled": False, "orders_enabled": False,
                "withdrawals_enabled": False,
            }
    except KrakenPublicAPIError as exc:
        # A public market-data outage must not permanently disable a healthy
        # account or strand existing holdings. No order is sent on this tick;
        # the next scheduler tick retries fresh market data.
        reason = str(exc)[:240]
        try:
            state = _clear_lease(state)
            worker = dict(state.get("worker") or {})
            worker.update({
                "status": "retry_wait",
                "last_error": reason,
                "last_blocker": "transient_kraken_market_data_unavailable",
                "last_transient_error_at": datetime.now(timezone.utc).isoformat(),
                "last_tick_at": datetime.now(timezone.utc).isoformat(),
            })
            state["worker"] = worker
            revision = save_live_state(state, revision)
            return {
                "ok": False, "status": "retry_wait",
                "reason": reason, "revision": revision,
                "live_enabled": bool(state.get("enabled")),
                "orders_enabled": False, "buying_enabled": False,
                "selling_enabled": False, "withdrawals_enabled": False,
            }
        except LiveStoreError:
            return {
                "ok": False, "status": "journal_unavailable",
                "reason": "Livejournalen kunde inte uppdateras; ingen ny order får skickas.",
                "live_enabled": False, "orders_enabled": False,
                "withdrawals_enabled": False,
            }
    except KrakenPrivateAPIError as exc:
        reason = str(exc)[:240]
        if _is_transient_private_error(exc):
            try:
                state = _clear_lease(state)
                worker = dict(state.get("worker") or {})
                worker.update({
                    "status": "retry_wait",
                    "last_error": reason,
                    "last_blocker": "transient_kraken_private_api_unavailable",
                    "last_transient_error_at": datetime.now(timezone.utc).isoformat(),
                    "last_tick_at": datetime.now(timezone.utc).isoformat(),
                })
                state["worker"] = worker
                revision = save_live_state(state, revision)
                return {
                    "ok": False, "status": "retry_wait", "reason": reason,
                    "revision": revision, "live_enabled": bool(state.get("enabled")),
                    "orders_enabled": False, "buying_enabled": False,
                    "selling_enabled": False, "withdrawals_enabled": False,
                }
            except LiveStoreError:
                return {
                    "ok": False, "status": "journal_unavailable",
                    "reason": "Livejournalen kunde inte uppdateras; ingen ny order får skickas.",
                    "live_enabled": False, "orders_enabled": False,
                    "withdrawals_enabled": False,
                }
        try:
            state = _halt(state, reason)
            revision = save_live_state(state, revision)
            return {
                "ok": False, "status": "emergency_stopped", "reason": reason,
                "revision": revision, "live_enabled": False,
                "orders_enabled": False, "withdrawals_enabled": False,
            }
        except LiveStoreError:
            return {
                "ok": False, "status": "journal_unavailable",
                "reason": "Livejournalen kunde inte uppdateras; ingen ny order får skickas.",
                "live_enabled": False, "orders_enabled": False,
                "withdrawals_enabled": False,
            }
    except LiveWorkerError as exc:
        reason = str(exc)[:240]
        if reason.startswith("Saknar färsk marknadsdata för innehav:"):
            try:
                state = _clear_lease(state)
                worker = dict(state.get("worker") or {})
                worker.update({
                    "status": "retry_wait",
                    "last_error": reason,
                    "last_blocker": "held_position_market_data_temporarily_missing",
                    "last_transient_error_at": datetime.now(timezone.utc).isoformat(),
                    "last_tick_at": datetime.now(timezone.utc).isoformat(),
                })
                state["worker"] = worker
                revision = save_live_state(state, revision)
                return {
                    "ok": False, "status": "retry_wait", "reason": reason,
                    "revision": revision, "live_enabled": bool(state.get("enabled")),
                    "orders_enabled": False, "buying_enabled": False,
                    "selling_enabled": False, "withdrawals_enabled": False,
                }
            except LiveStoreError:
                return {
                    "ok": False, "status": "journal_unavailable",
                    "reason": "Livejournalen kunde inte uppdateras; ingen ny order får skickas.",
                    "live_enabled": False, "orders_enabled": False,
                    "withdrawals_enabled": False,
                }
        try:
            state = _halt(state, reason)
            revision = save_live_state(state, revision)
            return {
                "ok": False, "status": "emergency_stopped", "reason": reason,
                "revision": revision, "live_enabled": False,
                "orders_enabled": False, "withdrawals_enabled": False,
            }
        except LiveStoreError:
            return {
                "ok": False, "status": "journal_unavailable",
                "reason": "Livejournalen kunde inte uppdateras; ingen ny order får skickas.",
                "live_enabled": False, "orders_enabled": False,
                "withdrawals_enabled": False,
            }
    except (
        StrategyDataError, KrakenPublicAPIError,
        LiveExecutionError, LiveStoreError, ValueError, KeyError, TypeError
    ) as exc:
        reason = str(exc)[:240]
        try:
            state = _halt(state, reason)
            revision = save_live_state(state, revision)
            return {
                "ok": False, "status": "emergency_stopped", "reason": reason,
                "revision": revision, "live_enabled": False,
                "orders_enabled": False, "withdrawals_enabled": False,
            }
        except LiveStoreError:
            return {
                "ok": False, "status": "journal_unavailable",
                "reason": "Livejournalen kunde inte uppdateras; ingen ny order får skickas.",
                "live_enabled": False, "orders_enabled": False,
                "withdrawals_enabled": False,
            }
