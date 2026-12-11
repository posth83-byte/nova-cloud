"""Safe Kraken market-data and paper-only trading endpoints."""
import hmac
import os
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Header, HTTPException, Query, Request, Response

from trading.kraken_monitor import (
    KrakenPublicAPIError, fetch_ohlc_candles, scan_markets,
    value_account_balances, fetch_chart_candles,
)
from trading.paper_engine import (
    PaperTradingError,
    activate_emergency_stop,
    create_initial_state,
    portfolio_snapshot,
    set_paper_enabled,
)
from trading.paper_store import PaperStoreError, load_or_create, save_state
from trading.backtest import run_sma_backtest
from trading.momentum_shadow import run_momentum_shadow_research
from trading.strategy import StrategyDataError, build_strategy_preview, fetch_eur_sek_rate
from trading.worker import run_paper_tick
from trading.opportunity_radar import rank_opportunities
from trading.news_radar import build_news_radar
from trading.news_context import enrich_opportunities_with_news
from trading.live_worker import (
    run_live_tick, _minimum_buy_budget_eur, _market_is_monitorable,
)
from trading.live_scheduler import is_live_tick_due
from trading.live_store import (
    LiveStoreError,
    load_or_create_live_state,
    save_live_state,
    list_recent_order_intents,
    list_recent_trade_events,
)
from trading.kraken_private import (
    KrakenPrivateAPIError,
    credentials_configured,
    run_read_only_preflight,
    validate_limit_order,
    get_account_balances,
    get_recent_closed_orders,
)
from decimal import Decimal, ROUND_DOWN

router = APIRouter(prefix="/api/trading", tags=["trading"])


def _control_guard(token: str | None):
    expected = os.getenv("TRADE_CONTROL_TOKEN", "").strip()
    if not expected:
        raise HTTPException(status_code=503, detail="Trade-kontroll är inte konfigurerad ännu.")
    supplied = (token or "").strip()
    if not supplied or not hmac.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8")):
        raise HTTPException(status_code=401, detail="Ogiltig Trade AI-kontrollnyckel.")


def _github_actions_guard(
    authorization: str | None, *, manual_start: bool = False,
    allowed_workflows: set[str] | None = None,
):
    """Verify a short-lived GitHub Actions OIDC token; no shared scheduler secret."""
    supplied = (authorization or "").strip()
    if not supplied.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="Schemaläggarens identitet saknas.")
    token = supplied[7:].strip()
    if not token:
        raise HTTPException(status_code=401, detail="Schemaläggarens identitet saknas.")
    try:
        import jwt
        client = jwt.PyJWKClient(
            "https://token.actions.githubusercontent.com/.well-known/jwks",
            cache_jwk_set=True,
            lifespan=300,
        )
        signing_key = client.get_signing_key_from_jwt(token)
        claims = jwt.decode(
            token,
            signing_key.key,
            algorithms=["RS256"],
            audience="nova-cloud-trade-worker",
            issuer="https://token.actions.githubusercontent.com",
            options={"require": ["exp", "iat", "iss", "aud", "repository", "ref", "event_name", "workflow_ref"]},
        )
    except Exception as exc:
        raise HTTPException(status_code=401, detail="Schemaläggarens identitet kunde inte verifieras.") from exc

    expected_workflows = allowed_workflows or {
        "posth83-byte/nova-cloud/.github/workflows/trade-paper-scheduler.yml@refs/heads/main"
    }
    if (
        claims.get("repository") != "posth83-byte/nova-cloud"
        or str(claims.get("repository_id")) != "1442711208"
        or claims.get("ref") != "refs/heads/main"
        or claims.get("workflow_ref") not in expected_workflows
    ):
        raise HTTPException(status_code=403, detail="Den här GitHub-workflowen är inte godkänd.")
    allowed_events = {"workflow_dispatch"} if manual_start else {"schedule", "workflow_dispatch", "push"}
    if claims.get("event_name") not in allowed_events:
        raise HTTPException(status_code=403, detail="Den här schemaläggningshändelsen är inte tillåten.")


def _manual_control_guard(
    token: str | None, authorization: str | None,
    allowed_workflows: set[str] | None = None,
):
    if token:
        _control_guard(token)
    else:
        if allowed_workflows is None:
            _github_actions_guard(authorization, manual_start=True)
        else:
            _github_actions_guard(
                authorization, manual_start=True, allowed_workflows=allowed_workflows
            )


def _live_server_gate_enabled() -> bool:
    return os.getenv("TRADE_LIVE_ENABLED", "").strip().lower() == "true"


def _live_orders_enabled(state: dict) -> bool:
    return (
        _live_server_gate_enabled()
        and bool(state.get("enabled"))
        and not bool(state.get("emergency_stop"))
        and credentials_configured()
    )


def _minimum_market_order_eur(markets: list[dict]) -> Decimal | None:
    requirements = []
    for row in markets:
        try:
            ask = Decimal(str(row.get("ask") or "0"))
            min_qty = Decimal(str(row.get("min_order_qty") or "0"))
            min_cost = Decimal(str(row.get("min_cost_quote") or "0"))
        except (TypeError, ValueError, ArithmeticError):
            continue
        required = max(min_cost, min_qty * ask)
        if ask > 0 and required > 0:
            requirements.append(required)
    return min(requirements) if requirements else None


def _load():
    try:
        return load_or_create(create_initial_state)
    except PaperStoreError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


def _save(state, revision):
    try:
        return save_state(state, revision)
    except PaperStoreError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.get("/status")
async def trading_status():
    return {
        "status": "online",
        "exchange": "Kraken",
        "market_data": "public_read_only",
        "mode": "paper_only",
        "orders_enabled": False,
        "withdrawals_enabled": False,
        "api_credentials_required": False,
        "next_step": "Scheduled paper-only SMA worker is available after manual activation; live orders remain disabled.",
    }


@router.get("/markets")
async def trading_markets(
    quote: str = Query(default="EUR", pattern="^(EUR|USD|eur|usd)$"),
    limit: int = Query(default=25, ge=1, le=50),
):
    try:
        return scan_markets(quote=quote, limit=limit)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except KrakenPublicAPIError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@router.get("/opportunities")
async def trading_opportunities(
    limit: int = Query(default=10, ge=1, le=20),
):
    """Rank liquid Kraken EUR markets for closer monitoring; never place orders."""
    try:
        state, _revision = _load()
        fx = fetch_eur_sek_rate()
        market_data = scan_markets(quote="EUR", limit=50)
        result = rank_opportunities(
            market_data.get("markets", []),
            equity_sek=float(state.get("starting_cash") or "200.00"),
            eur_sek=float(fx["rate"]),
            limit=limit,
        )
        result["fx"] = fx
        result["paper_balance_sek"] = float(state.get("cash") or "0")
        result["worker_last_tick_at"] = (state.get("worker") or {}).get("last_tick_at")
        return result
    except (StrategyDataError, KrakenPublicAPIError) as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    except (TypeError, ValueError, KeyError) as exc:
        raise HTTPException(status_code=503, detail="Möjlighetsradarn kunde inte beräkna en säker topplista.") from exc


@router.get("/paper")
async def paper_status():
    state, revision = _load()
    worker = state.get("worker", {})
    marks = {}
    marked_at = worker.get("last_marked_at")
    if marked_at:
        try:
            mark_time = datetime.fromisoformat(str(marked_at).replace("Z", "+00:00"))
            if (datetime.now(timezone.utc) - mark_time).total_seconds() <= 1800:
                marks = worker.get("last_marks_sek", {})
        except (TypeError, ValueError):
            marks = {}
    try:
        snapshot = portfolio_snapshot(state, marks)
        snapshot["valuation_status"] = "complete"
    except PaperTradingError:
        snapshot = {
            "mode": "paper_only", "currency": "SEK",
            "paper_enabled": bool(state.get("paper_enabled")),
            "emergency_stop": bool(state.get("emergency_stop")),
            "cash": state.get("cash"), "equity": None,
            "starting_cash": state.get("starting_cash"),
            "total_pnl": None, "realized_pnl": state.get("realized_pnl"),
            "positions": state.get("positions", {}),
            "trade_count": len(state.get("trades", [])),
            "orders_enabled": False, "withdrawals_enabled": False,
            "valuation_status": "awaiting_fresh_sek_market_marks",
        }
    visible_risk = dict(state.get("risk") or {})
    visible_risk.pop("daily_loss_limit_pct", None)
    snapshot.update({
        "revision": revision,
        "storage": "supabase",
        "history": state.get("trades", [])[-25:],
        "risk": visible_risk,
        "stop_reason": state.get("stop_reason"),
        "worker": worker,
    })
    return snapshot


@router.post("/paper/start")
async def paper_start(
    x_trade_control_token: str | None = Header(default=None),
    authorization: str | None = Header(default=None),
):
    _manual_control_guard(x_trade_control_token, authorization)
    state, revision = _load()
    try:
        updated = set_paper_enabled(state, True)
    except PaperTradingError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    next_revision = _save(updated, revision)
    return {"ok": True, "paper_enabled": True, "revision": next_revision, "orders_enabled": False}


@router.post("/paper/pause")
async def paper_pause(
    x_trade_control_token: str | None = Header(default=None),
    authorization: str | None = Header(default=None),
):
    _manual_control_guard(x_trade_control_token, authorization)
    state, revision = _load()
    updated = set_paper_enabled(state, False)
    next_revision = _save(updated, revision)
    return {"ok": True, "paper_enabled": False, "revision": next_revision, "orders_enabled": False}


@router.post("/paper/emergency-stop")
async def paper_emergency_stop(
    reason: str = "Manuellt nödstopp",
    x_trade_control_token: str | None = Header(default=None),
    authorization: str | None = Header(default=None),
):
    _manual_control_guard(x_trade_control_token, authorization)
    state, revision = _load()
    updated = activate_emergency_stop(state, reason)
    next_revision = _save(updated, revision)
    return {"ok": True, "paper_enabled": False, "emergency_stop": True, "revision": next_revision, "orders_enabled": False}


@router.post("/paper/worker-tick")
async def paper_worker_tick(
    x_trade_control_token: str | None = Header(default=None),
    authorization: str | None = Header(default=None),
):
    """Authenticated scheduler hook; only advances the simulation-only ledger."""
    if x_trade_control_token:
        _control_guard(x_trade_control_token)
    else:
        _github_actions_guard(authorization)
    try:
        return run_paper_tick()
    except PaperStoreError as exc:
        raise HTTPException(status_code=503, detail="Trade AI kunde inte läsa eller spara pappersjournalen.") from exc
    except Exception as exc:
        # Keep internal details out of the public response and never log secrets.
        raise HTTPException(status_code=503, detail="Trade AI:s schemalagda körning misslyckades säkert.") from exc


@router.get("/paper/strategy-preview")
async def paper_strategy_preview():
    """Return a read-only watchlist with EUR prices converted to SEK."""
    try:
        state, _revision = _load()
        fx = fetch_eur_sek_rate()
        market_data = scan_markets(quote="EUR", limit=50)
        return build_strategy_preview(
            market_data.get("markets", []),
            fx,
            equity_sek=float(state.get("starting_cash") or "200.00"),
        )
    except (StrategyDataError, KrakenPublicAPIError) as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=503, detail="Trade AI kunde inte beräkna en säker förhandsanalys.") from exc



@router.get("/paper/backtest")
async def paper_backtest(
    pair: str = Query(default="XBT/EUR", pattern="^[A-Z0-9]+/EUR$"),
):
    """Run a fixed SMA strategy on closed historical Kraken candles; simulation only."""
    try:
        state, _revision = _load()
        history = fetch_ohlc_candles(pair, interval=60)
        market_scan = scan_markets(quote="EUR", limit=100, include_all=True)
        markets = market_scan.get("markets", [])
        current_market = next(
            (row for row in markets if row.get("symbol", "").upper() == pair.upper()),
            None,
        )
        if current_market is None:
            raise HTTPException(status_code=422, detail="Marknaden saknar verifierad aktuell spreaddata.")
        fx = fetch_eur_sek_rate()
        result = run_sma_backtest(
            history["candles"],
            fx_sek_per_eur=float(fx["rate"]),
            starting_cash_sek=float(state.get("starting_cash") or "200.00"),
            min_order_qty=float(history["min_order_qty"]),
            min_cost_eur=float(history["min_cost_eur"]),
            spread_pct=float(current_market["spread_pct"]),
        )
        result["market"] = pair
        result["candle_interval_minutes"] = 60
        result["fx_reference"] = fx
        result["orders_enabled"] = False
        result["withdrawals_enabled"] = False
        return result
    except (StrategyDataError, KrakenPublicAPIError) as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except (TypeError, KeyError) as exc:
        raise HTTPException(status_code=503, detail="Trade AI kunde inte beräkna ett säkert historiskt test.") from exc


@router.post("/live/worker-tick")
async def live_worker_tick(
    x_trade_control_token: str | None = Header(default=None),
    authorization: str | None = Header(default=None),
):
    """Authenticated scheduled tick; no work is performed unless live state is enabled."""
    if x_trade_control_token:
        _control_guard(x_trade_control_token)
    else:
        _github_actions_guard(authorization, allowed_workflows={
            "posth83-byte/nova-cloud/.github/workflows/trade-paper-scheduler.yml@refs/heads/main",
            "posth83-byte/nova-cloud/.github/workflows/trade-live-scheduler.yml@refs/heads/main",
            "posth83-byte/nova-cloud/.github/workflows/trade-live-scheduler-v2.yml@refs/heads/main",
        })
    try:
        state, _revision = load_or_create_live_state()
        if not is_live_tick_due(
            (state.get("worker") or {}).get("last_tick_at"),
            min_interval_seconds=240,
        ):
            return {
                "ok": True, "status": "recent_tick_skipped",
                "live_enabled": bool(state.get("enabled")),
                "orders_enabled": False, "withdrawals_enabled": False,
            }
        return run_live_tick()
    except (LiveStoreError, KrakenPrivateAPIError) as exc:
        raise HTTPException(
            status_code=503,
            detail="Livehandelns säkerhetskontroll misslyckades; inga nya order får skickas.",
        ) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=503,
            detail="Livehandelns schemalagda körning stoppades säkert.",
        ) from exc


def _dashboard_guard(token: str | None, cookie_token: str | None = None):
    expected = os.getenv("TRADE_DASHBOARD_TOKEN", "").strip()
    if not expected:
        raise HTTPException(status_code=503, detail="Trade AI-dashboardens läsnyckel är inte konfigurerad.")
    supplied = (token or cookie_token or "").strip()
    if not supplied or not hmac.compare_digest(supplied, expected):
        raise HTTPException(status_code=401, detail="Dashboardnyckeln saknas eller är ogiltig.")


@router.post("/live/session")
async def create_live_dashboard_session(response: Response, x_trade_dashboard_token: str | None = Header(default=None)):
    """Exchange the dashboard read token for a protected browser session."""
    _dashboard_guard(x_trade_dashboard_token)
    response.set_cookie(key="trade_dashboard_session", value=os.getenv("TRADE_DASHBOARD_TOKEN", "").strip(),
        max_age=60 * 60 * 24 * 30, httponly=True, secure=True, samesite="strict", path="/api/trading/live")
    return {"authenticated": True}


@router.delete("/live/session")
async def delete_live_dashboard_session(response: Response):
    response.delete_cookie(key="trade_dashboard_session", httponly=True, secure=True,
        samesite="strict", path="/api/trading/live")
    return {"authenticated": False}


def _trade_history_performance(events: list[dict[str, Any]]) -> dict[str, Any]:
    """Summarize durable fills; realized PnL is already net of recorded trade fees."""
    totals = {
        "buy_fills": 0,
        "sell_fills": 0,
        "known_realized_sells": 0,
        "profitable_sells": 0,
        "losing_sells": 0,
        "breakeven_sells": 0,
        "unknown_basis_sells": 0,
    }
    total_fees = Decimal("0")
    realized_total = Decimal("0")
    pair_rows: dict[str, dict[str, Any]] = {}

    def amount(value: Any) -> Decimal:
        try:
            return Decimal(str(value or "0"))
        except (ArithmeticError, TypeError, ValueError):
            return Decimal("0")

    for event in events:
        if not isinstance(event, dict):
            continue
        side = str(event.get("side") or "").lower()
        pair = str(event.get("pair") or "UNKNOWN").upper()
        if side not in {"buy", "sell"}:
            continue
        total_fees += amount(event.get("fee_sek"))
        row = pair_rows.setdefault(pair, {
            "symbol": pair, "buy_fills": 0, "sell_fills": 0,
            "known_realized_sells": 0, "profitable_sells": 0,
            "losing_sells": 0, "unknown_basis_sells": 0,
            "realized_pnl_sek_after_fees": Decimal("0"),
            "recorded_fees_sek": Decimal("0"),
        })
        row["recorded_fees_sek"] += amount(event.get("fee_sek"))
        if side == "buy":
            totals["buy_fills"] += 1
            row["buy_fills"] += 1
            continue
        totals["sell_fills"] += 1
        row["sell_fills"] += 1
        realized = event.get("realized_pnl_sek")
        if str(event.get("realized_pnl_status") or "") != "known" or realized is None:
            totals["unknown_basis_sells"] += 1
            row["unknown_basis_sells"] += 1
            continue
        pnl = amount(realized)
        totals["known_realized_sells"] += 1
        row["known_realized_sells"] += 1
        realized_total += pnl
        row["realized_pnl_sek_after_fees"] += pnl
        if pnl > 0:
            totals["profitable_sells"] += 1
            row["profitable_sells"] += 1
        elif pnl < 0:
            totals["losing_sells"] += 1
            row["losing_sells"] += 1
        else:
            totals["breakeven_sells"] += 1

    known = totals["known_realized_sells"]
    win_rate = (
        (Decimal(totals["profitable_sells"]) / Decimal(known) * Decimal("100"))
        if known else Decimal("0")
    )
    average = realized_total / Decimal(known) if known else Decimal("0")
    by_pair = []
    for row in pair_rows.values():
        by_pair.append({
            **row,
            "realized_pnl_sek_after_fees": str(row["realized_pnl_sek_after_fees"].quantize(Decimal("0.01"))),
            "recorded_fees_sek": str(row["recorded_fees_sek"].quantize(Decimal("0.01"))),
        })
    by_pair.sort(key=lambda row: Decimal(row["realized_pnl_sek_after_fees"]))
    return {
        **totals,
        "realized_pnl_sek_after_fees": str(realized_total.quantize(Decimal("0.01"))),
        "average_realized_pnl_per_known_sell_sek": str(average.quantize(Decimal("0.01"))),
        "recorded_fees_sek": str(total_fees.quantize(Decimal("0.01"))),
        "win_rate_pct": str(win_rate.quantize(Decimal("0.01"))),
        "by_pair": by_pair[:30],
    }


@router.get("/live/dashboard")
async def live_dashboard(request: Request, x_trade_dashboard_token: str | None = Header(default=None)):
    """Private, read-only Kraken account and live portfolio dashboard."""
    _dashboard_guard(x_trade_dashboard_token, request.cookies.get("trade_dashboard_session"))
    try:
        state, revision = load_or_create_live_state()
        fx = fetch_eur_sek_rate()
        rate = Decimal(str(fx["rate"]))
        account = run_read_only_preflight(rate)
        balances = get_account_balances()
        valuation = value_account_balances(balances, float(rate))
        asset_by_code = {row["asset"]: row for row in valuation["assets"]}
        dashboard_warnings = []
        try:
            durable_trade_history = list_recent_trade_events(500)
            trade_history_storage = "durable_supabase"
        except Exception as exc:
            durable_trade_history = list(state.get("trades") or [])[-100:][::-1]
            trade_history_storage = "state_fallback"
            dashboard_warnings.append(
                "Den beständiga handelshistoriken tillfälligt otillgänglig: "
                + type(exc).__name__
            )
        try:
            markets = scan_markets(quote="EUR", limit=100).get("markets", [])
        except Exception as exc:
            markets = []
            dashboard_warnings.append("Marknadsradarn tillfälligt otillgänglig: " + type(exc).__name__)
        market_by_symbol = {
            str(row.get("symbol") or "").upper(): row for row in markets
        }
        recorded_residuals = {
            str(row.get("symbol") or "").upper(): row
            for row in list((state.get("worker") or {}).get("untradeable_residuals") or [])
        }
        positions = []
        locked_residuals = []
        for symbol, position in dict(state.get("positions") or {}).items():
            base_asset = str(position.get("base_asset") or "").upper()
            market = asset_by_code.get(base_asset)
            quantity = Decimal(str(position.get("quantity") or "0"))
            cost_per_unit = Decimal(str(position.get("cost_basis_sek") or "0"))
            price_eur = Decimal(str(market["price_eur"])) if market else None
            market_value = (quantity * price_eur * rate) if price_eur is not None else None
            market_value_eur = (quantity * price_eur) if price_eur is not None else None
            cost_value = quantity * cost_per_unit
            market_rules = market_by_symbol.get(str(symbol).upper()) or {}
            min_qty = Decimal(str(market_rules.get("min_order_qty") or "0"))
            min_cost = Decimal(str(market_rules.get("min_cost_quote") or "0"))
            recorded_residual = recorded_residuals.get(str(symbol).upper())
            below_exchange_minimum = bool(
                recorded_residual
                or (min_qty > 0 and quantity < min_qty)
                or (min_cost > 0 and market_value_eur is not None and market_value_eur < min_cost)
            )
            position_row = {
                "symbol": symbol,
                "base_asset": base_asset,
                "quantity": str(quantity),
                "cost_basis_sek_per_unit": str(cost_per_unit),
                "basis_estimated": bool(position.get("basis_estimated", False)),
                "reconciled_from_kraken_balance": bool(position.get("reconciled_from_kraken_balance", False)),
                "price_eur": str(price_eur) if price_eur is not None else None,
                "market_value_sek": str(market_value.quantize(Decimal("0.01"))) if market_value is not None else None,
                "cost_value_sek": str(cost_value.quantize(Decimal("0.01"))),
                "unrealized_pnl_sek": (
                    str((market_value - cost_value).quantize(Decimal("0.01")))
                    if market_value is not None and not position.get("basis_estimated", False)
                    else None
                ),
                "valuation_status": (
                    "estimated_basis" if position.get("basis_estimated", False)
                    else "priced" if market_value is not None else "price_unavailable"
                ),
                "sellability_status": (
                    "locked_residual_below_kraken_minimum"
                    if below_exchange_minimum else "not_currently_blocked"
                ),
            }
            if below_exchange_minimum:
                locked_residuals.append({
                    **position_row,
                    "status": "locked_residual",
                    "reason": (
                        recorded_residual.get("reason")
                        if recorded_residual else
                        "under_kraken_minimum_quantity_or_order_value"
                    ),
                    "minimum_quantity": str(min_qty) if min_qty > 0 else None,
                    "minimum_value_eur": str(min_cost) if min_cost > 0 else None,
                })
            else:
                positions.append(position_row)
        eur_balance = Decimal(str(account["eur_balance"]))
        available_eur_sek = (eur_balance * rate).quantize(Decimal("0.01"))
        # Account balance and valuation above are the dashboard's critical path.
        # Optional market/news/history panels must never hide a valid Kraken total.
        minimum_order_eur = _minimum_market_order_eur(markets)
        can_afford_minimum_order = (
            minimum_order_eur is not None and eur_balance >= minimum_order_eur
        )
        # Match the live worker's actual new-entry eligibility: exclude held
        # pairs, restricted assets, wide-spread markets and low-turnover pairs.
        held_symbols = set(dict(state.get("positions") or {}).keys())
        restricted_assets = {
            str(asset).upper()
            for asset in (state.get("worker") or {}).get("region_restricted_assets", [])
        }
        buy_markets = []
        for row in markets:
            try:
                ask = Decimal(str(row.get("ask") or "0"))
                bid = Decimal(str(row.get("bid") or "0"))
                spread = Decimal(str(row.get("spread_pct") or "99"))
                turnover = Decimal(str(row.get("volume_24h_quote_est") or "0"))
            except (TypeError, ValueError, ArithmeticError):
                continue
            symbol = str(row.get("symbol") or "").upper()
            base_asset = str(
                row.get("base_asset") or symbol.split("/", 1)[0]
            ).upper()
            if (
                not symbol or ask <= 0 or bid <= 0 or ask < bid
                or base_asset in restricted_assets
                or not _market_is_monitorable(spread, turnover, False)
            ):
                continue
            buy_markets.append(row)
        risk_settings = dict(state.get("risk") or {})
        minimum_buy_budget_eur = _minimum_buy_budget_eur(
            buy_markets,
            held_symbols,
            fee_rate=Decimal(str(risk_settings.get("fee_rate") or "0.004")),
            slippage_rate=Decimal(str(risk_settings.get("slippage_rate") or "0.0015")),
        )
        cash_buy_blocked = (
            minimum_buy_budget_eur is not None
            and eur_balance < minimum_buy_budget_eur
        )
        try:
            # Candidates remain watch-only until the exchange minimum is affordable.
            radar = rank_opportunities(
                markets,
                equity_sek=max(0.0, float(available_eur_sek)),
                eur_sek=float(rate),
                limit=15,
            )
        except Exception as exc:
            radar = {"candidates": []}
            dashboard_warnings.append("Möjlighetsradarn tillfälligt otillgänglig: " + type(exc).__name__)
        try:
            news_radar = build_news_radar()
        except Exception as exc:
            news_radar = {"status": "unavailable", "items": []}
            dashboard_warnings.append("Nyhetsradarn tillfälligt otillgänglig: " + type(exc).__name__)
        try:
            radar["candidates"] = enrich_opportunities_with_news(
                radar.get("candidates", []), news_radar
            )
        except Exception as exc:
            dashboard_warnings.append("Nyhetskontext tillfälligt otillgänglig: " + type(exc).__name__)
        try:
            intents = list_recent_order_intents(30)
        except Exception as exc:
            intents = []
            dashboard_warnings.append("Orderjournalen tillfälligt otillgänglig: " + type(exc).__name__)
        try:
            kraken_closed_orders = get_recent_closed_orders(50)
        except Exception as exc:
            kraken_closed_orders = []
            dashboard_warnings.append("Krakens orderhistorik tillfälligt otillgänglig: " + type(exc).__name__)
        orders_enabled = _live_orders_enabled(state)
        worker_status = dict(state.get("worker") or {})
        drawdown_buy_blocked = bool(worker_status.get("last_drawdown_buy_blocked", False))
        configured_sell_only_mode = bool(state.get("sell_only_mode"))
        cash_buy_blocked = (
            minimum_buy_budget_eur is not None
            and eur_balance < minimum_buy_budget_eur
        )
        sell_only_mode = configured_sell_only_mode or cash_buy_blocked
        buying_enabled = (
            orders_enabled and not drawdown_buy_blocked
            and not configured_sell_only_mode and not cash_buy_blocked
        )
        visible_risk = dict(state.get("risk") or {})
        visible_risk.pop("daily_loss_limit_pct", None)
        safe_intents = []
        for row in intents:
            exchange = row.get("exchange_result") or {}
            safe_intents.append({
                "client_order_id": row.get("client_order_id"),
                "txid": row.get("txid"),
                "symbol": row.get("pair_symbol"),
                "side": row.get("side"),
                "status": row.get("status"),
                "volume": row.get("volume"),
                "limit_price": row.get("limit_price"),
                "filled_volume": exchange.get("vol_exec"),
                "fill_cost_eur": exchange.get("cost"),
                "fee_eur": exchange.get("fee"),
                "created_at": row.get("created_at"),
                "updated_at": row.get("updated_at"),
                "ledger_applied": bool(row.get("ledger_applied")),
            })
        return {
            "provider": "Kraken private balance + public spot valuation",
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "account": {
                "total_value_eur": valuation["total_eur"],
                "total_value_sek": valuation["total_sek"],
                "available_eur": str(eur_balance),
                "available_eur_sek": str(available_eur_sek),
                "spendable_balance_source": "Kraken EUR cash balance",
                "minimum_market_order_eur": str(minimum_order_eur) if minimum_order_eur is not None else None,
                "minimum_market_order_sek": str((minimum_order_eur * rate).quantize(Decimal("0.01"))) if minimum_order_eur is not None else None,
                "can_afford_minimum_order": can_afford_minimum_order,
                "minimum_buy_budget_eur": (
                    str(minimum_buy_budget_eur)
                    if minimum_buy_budget_eur is not None else None
                ),
                "minimum_buy_budget_sek": (
                    str((minimum_buy_budget_eur * rate).quantize(Decimal("0.01")))
                    if minimum_buy_budget_eur is not None else None
                ),
                "can_afford_minimum_buy_budget": (
                    not cash_buy_blocked if minimum_buy_budget_eur is not None else None
                ),
                "open_orders_count": account["open_orders_count"],
                "valuation_complete": valuation["valuation_complete"],
                "unpriced_assets": valuation["unpriced_assets"],
                "assets": valuation["assets"],
                "closed_orders": kraken_closed_orders,
                "fx": {"eur_sek": str(rate), "date": fx.get("date"), "source": fx.get("source")},
            },
            "opportunities": radar.get("candidates", []),
            "news_intelligence": news_radar,
            "trade_ai": {
                "live_enabled": bool(state.get("enabled")),
                "server_gate_enabled": _live_server_gate_enabled(),
                "orders_enabled": orders_enabled,
                "buying_enabled": buying_enabled,
                "selling_enabled": orders_enabled,
                "sell_only_mode": sell_only_mode,
                "trading_mode": ("live_spot_sell_only" if orders_enabled and sell_only_mode else "live_spot" if orders_enabled else "disabled"),
                "buy_blocked_reason": (
                    (
                        "Tillgängligt EUR-saldo understiger minsta köpbudget inklusive avgifts- och prisreserv ("
                        + str(minimum_buy_budget_eur) + " EUR); befintliga innehav bevakas fortfarande för försäljning."
                    )
                    if cash_buy_blocked else
                    "Säljläge aktivt – nya köp är avstängda."
                    if configured_sell_only_mode else
                    worker_status.get("last_blocker") if drawdown_buy_blocked else None
                ),
                "emergency_stop": bool(state.get("emergency_stop")),
                "cash_ledger_sek": state.get("cash_sek"),
                "positions": positions,
                "position_count": len(positions),
                "locked_residuals": locked_residuals,
                "locked_residual_count": len(locked_residuals),
                "realized_pnl_sek": state.get("realized_pnl_sek"),
                "day_start_equity_sek": state.get("day_start_equity_sek"),
                "trades": durable_trade_history,
                "trade_history_storage": trade_history_storage,
                "performance": _trade_history_performance(durable_trade_history),
                "order_intents": safe_intents,
                "worker": state.get("worker") or {},
                "risk": visible_risk,
                "revision": revision,
            },
            "budget_policy": "all_available_kraken_eur_balance",
            "orders_enabled": orders_enabled,
            "withdrawals_enabled": False,
            "valuation_status": "complete" if valuation["valuation_complete"] else "partial_unpriced_assets",
            "dashboard_warnings": dashboard_warnings,
        }
    except HTTPException:
        raise
    except (LiveStoreError, StrategyDataError, KrakenPrivateAPIError, KrakenPublicAPIError, ValueError, TypeError) as exc:
        raise HTTPException(status_code=503, detail="Kraken-kontot kunde inte värderas säkert just nu. Försök igen senare.") from exc


@router.get("/live/chart")
async def live_dashboard_chart(
    pair: str = Query(..., pattern="^[A-Z0-9]+/EUR$"),
    period: str = Query(default="24h", pattern="^(1h|24h|7d)$"),
):
    """Read-only market chart for a selected Kraken EUR pair."""
    try:
        interval, limit = (5, 12) if period == "1h" else (60, 24) if period == "24h" else (60, 168)
        return fetch_chart_candles(pair, interval, limit)
    except (ValueError, KrakenPublicAPIError) as exc:
        raise HTTPException(status_code=502, detail="Kursgrafen kunde inte hämtas från Kraken just nu.") from exc


@router.get("/live/research")
async def live_momentum_shadow_research(
    request: Request,
    symbol: str = Query(..., min_length=4, max_length=24),
    x_trade_dashboard_token: str | None = Header(default=None),
):
    """Run a private, read-only, fee-aware paper study for one Kraken EUR pair."""
    _dashboard_guard(
        x_trade_dashboard_token,
        request.cookies.get("trade_dashboard_session"),
    )
    normalized = str(symbol or "").strip().upper()
    base, separator, quote = normalized.partition("/")
    if (
        not separator or quote != "EUR" or not base
        or not all(char.isalnum() or char in ".-_" for char in base)
    ):
        raise HTTPException(status_code=400, detail="Ange ett giltigt Kraken-par i EUR, exempelvis XBT/EUR.")
    try:
        state, _ = load_or_create_live_state()
        markets = scan_markets(
            quote="EUR", limit=1, include_symbols=[normalized]
        ).get("markets") or []
        market = next(
            (row for row in markets if str(row.get("symbol") or "").upper() == normalized),
            None,
        )
        if not market:
            raise HTTPException(status_code=404, detail="Marknaden finns inte i Krakens EUR-lista.")
        candle_data = fetch_ohlc_candles(
            normalized,
            interval=5,
            api_pair=market.get("api_pair"),
            min_order_qty=market.get("min_order_qty"),
            min_cost_eur=market.get("min_cost_quote"),
        )
        risk = state.get("risk") or {}
        spread_pct = float(market.get("spread_pct") or 0.20)
        fee_rate = float(risk.get("fee_rate") or 0.01)
        slippage_rate = float(risk.get("slippage_rate") or 0.0015)
        research = run_momentum_shadow_research(
            candle_data.get("candles") or [],
            spread_pct=spread_pct,
            fee_rate=fee_rate,
            slippage_rate=slippage_rate,
        )
        return {
            "symbol": normalized,
            "interval_minutes": candle_data.get("interval_minutes", 5),
            "research": research,
        }
    except HTTPException:
        raise
    except LiveStoreError as exc:
        raise HTTPException(status_code=503, detail="Trade AI-inställningarna kunde inte läsas.") from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except KrakenPublicAPIError as exc:
        raise HTTPException(status_code=502, detail="Krakens historiska marknadsdata kunde inte hämtas.") from exc


@router.get("/live/status")
async def live_status():
    """Show isolated live ledger and readiness without exposing private data."""
    try:
        state, revision = load_or_create_live_state()
    except LiveStoreError as exc:
        raise HTTPException(status_code=503, detail="Livejournalen är inte tillgänglig.") from exc
    gate_enabled = _live_server_gate_enabled()
    creds_ready = credentials_configured()
    orders_enabled = gate_enabled and bool(state.get("enabled")) and not bool(state.get("emergency_stop")) and creds_ready
    worker_status = dict(state.get("worker") or {})
    drawdown_buy_blocked = bool(worker_status.get("last_drawdown_buy_blocked", False))
    sell_only_mode = bool(state.get("sell_only_mode"))
    buying_enabled = orders_enabled and not drawdown_buy_blocked and not sell_only_mode
    visible_risk = dict(state.get("risk") or {})
    visible_risk.pop("daily_loss_limit_pct", None)
    if state.get("emergency_stop"):
        mode = "live_spot_emergency_stopped"
    elif orders_enabled and sell_only_mode:
        mode = "live_spot_sell_only"
    elif orders_enabled:
        mode = "live_spot"
    elif not gate_enabled:
        mode = "live_spot_server_gate_disabled"
    elif not creds_ready:
        mode = "live_spot_credentials_missing"
    else:
        mode = "live_spot_not_armed"
    return {
        "mode": mode,
        "exchange": "Kraken Spot",
        "credentials_configured": creds_ready,
        "server_gate_enabled": gate_enabled,
        "private_api_preflight_available": credentials_configured(),
        "live_enabled": bool(state.get("enabled")),
        "emergency_stop": bool(state.get("emergency_stop")),
        "stop_reason": state.get("stop_reason"),
        "cash_sek": state.get("cash_sek"),
        "positions": state.get("positions", {}),
        "realized_pnl_sek": state.get("realized_pnl_sek"),
        "revision": revision,
        "risk": visible_risk,
        "worker": worker_status,
        "orders_enabled": orders_enabled,
        "buying_enabled": buying_enabled,
        "selling_enabled": orders_enabled,
        "sell_only_mode": sell_only_mode,
        "buy_blocked_reason": ("Säljläge aktivt – nya köp är avstängda." if sell_only_mode else worker_status.get("last_blocker") if drawdown_buy_blocked else None),
        "trading_mode": "live_spot_sell_only" if orders_enabled and sell_only_mode else mode,
        "withdrawals_enabled": False,
        "budget_policy": "all_available_kraken_eur_balance",
        "live_order_engine": "guarded_autonomous_spot_worker",
        "next_step": (
            "Nya köp är tillfälligt blockerade av portföljens nedgång; befintliga innehav fortsätter bevakas för sälj."
            if orders_enabled and drawdown_buy_blocked else
            "Liveorder kan skickas när köpbudget och marknadssignal räcker."
            if orders_enabled else
            "Liveorder är spärrad tills servergrind, Kraken-nycklar och aktiverat livekonto är klara."
        ),
    }


@router.post("/live/sell-only/start")
async def live_sell_only_start(
    x_trade_control_token: str | None = Header(default=None),
    authorization: str | None = Header(default=None),
):
    """Re-arm exits for existing holdings while hard-blocking all buys."""
    _manual_control_guard(
        x_trade_control_token, authorization,
        allowed_workflows={
            "posth83-byte/nova-cloud/.github/workflows/trade-live-scheduler.yml@refs/heads/main",
            "posth83-byte/nova-cloud/.github/workflows/trade-live-scheduler-v2.yml@refs/heads/main"
        },
    )
    if not _live_server_gate_enabled():
        raise HTTPException(status_code=409, detail="Livehandelns servergrind är avstängd.")
    try:
        state, revision = load_or_create_live_state()
        fx = fetch_eur_sek_rate()
        preflight = run_read_only_preflight(Decimal(str(fx["rate"])))
        if not preflight.get("connected") or not preflight.get("open_orders_clear"):
            raise HTTPException(status_code=409, detail="Kraken-kontot eller öppna order klarade inte säkerhetskontrollen.")
        previous_stop_reason = state.get("stop_reason")
        state["enabled"] = True
        state["emergency_stop"] = False
        state["stop_reason"] = None
        state["sell_only_mode"] = True
        state["sell_only_armed_at"] = datetime.now(timezone.utc).isoformat()
        state["sell_only_previous_stop_reason"] = str(previous_stop_reason or "")[:240]
        worker = dict(state.get("worker") or {})
        worker.update({
            "status": "armed_sell_only", "last_error": None,
            "last_blocker": "sell_only_mode_new_buys_disabled",
            "last_buying_enabled": False, "last_selling_enabled": True,
            "sell_only_mode": True,
        })
        state["worker"] = worker
        next_revision = save_live_state(state, revision)
    except HTTPException:
        raise
    except (LiveStoreError, StrategyDataError, KrakenPrivateAPIError) as exc:
        raise HTTPException(status_code=503, detail="Säljbevakning kunde inte återaktiveras säkert.") from exc
    return {
        "ok": True, "live_enabled": True, "sell_only_mode": True,
        "buying_enabled": False, "selling_enabled": True,
        "open_orders_clear": True, "withdrawals_enabled": False,
        "revision": next_revision,
    }


@router.post("/live/start")
async def live_start(
    x_trade_control_token: str | None = Header(default=None),
    authorization: str | None = Header(default=None),
):
    """Arm live trading only after server gate and fresh Kraken preflight pass."""
    _manual_control_guard(
        x_trade_control_token,
        authorization,
        allowed_workflows={
            "posth83-byte/nova-cloud/.github/workflows/trade-live-scheduler.yml@refs/heads/main",
            "posth83-byte/nova-cloud/.github/workflows/trade-live-scheduler-v2.yml@refs/heads/main"
        },
    )
    if os.getenv("TRADE_LIVE_ENABLED", "").strip().lower() != "true":
        raise HTTPException(
            status_code=409,
            detail="Livehandelns servergrind är fortfarande avstängd.",
        )
    try:
        state, revision = load_or_create_live_state()
        if state.get("emergency_stop"):
            raise HTTPException(
                status_code=409,
                detail="Nödstoppet är aktivt och måste granskas separat.",
            )
        was_sell_only = bool(state.get("sell_only_mode"))
        fx = fetch_eur_sek_rate()
        preflight = run_read_only_preflight(Decimal(str(fx["rate"])))
        if not preflight.get("connected") or not preflight.get("open_orders_clear"):
            raise HTTPException(
                status_code=409,
                detail="Kraken-kontot klarade inte livehandelns säkerhetskontroll.",
            )
        # A full arm is the explicit, OIDC-guarded transition out of sell-only.
        # Keep the emergency-stop and fresh Kraken preflight checks above intact.
        state["enabled"] = True
        state["sell_only_mode"] = False
        worker = dict(state.get("worker") or {})
        worker.update({
            "status": "armed",
            "last_error": None,
            "armed_at": datetime.now(timezone.utc).isoformat(),
            "sell_only_mode": False,
            "last_selling_enabled": True,
            "last_buying_enabled": True,
        })
        if was_sell_only:
            worker["last_blocker"] = None
            # The last tick may have run immediately before this mode transition
            # while buys were still blocked. Preserve its timestamp for audit,
            # but let the first post-rearm scheduler tick evaluate the new mode.
            previous_tick = worker.pop("last_tick_at", None)
            if previous_tick:
                worker["last_tick_before_rearm"] = previous_tick
        state["worker"] = worker
        next_revision = save_live_state(state, revision)
    except HTTPException:
        raise
    except (LiveStoreError, StrategyDataError, KrakenPrivateAPIError) as exc:
        raise HTTPException(
            status_code=503,
            detail="Livehandel kunde inte aktiveras säkert.",
        ) from exc
    return {
        "ok": True, "live_enabled": True, "mode": "live_spot",
        "budget_policy": "all_available_kraken_eur_balance", "open_orders_clear": True,
        "withdrawals_enabled": False, "revision": next_revision,
    }


@router.post("/live/pause")
async def live_pause(
    x_trade_control_token: str | None = Header(default=None),
    authorization: str | None = Header(default=None),
):
    """Disable future live worker ticks; does not cancel exchange orders."""
    _manual_control_guard(
        x_trade_control_token,
        authorization,
        allowed_workflows={
            "posth83-byte/nova-cloud/.github/workflows/trade-live-scheduler.yml@refs/heads/main",
            "posth83-byte/nova-cloud/.github/workflows/trade-live-scheduler-v2.yml@refs/heads/main"
        },
    )
    try:
        state, revision = load_or_create_live_state()
        state["enabled"] = False
        worker = dict(state.get("worker") or {})
        worker["status"] = "paused"
        state["worker"] = worker
        next_revision = save_live_state(state, revision)
    except LiveStoreError as exc:
        raise HTTPException(status_code=503, detail="Livejournalen kunde inte pausas säkert.") from exc
    return {
        "ok": True, "live_enabled": False, "revision": next_revision,
        "open_exchange_orders_cancelled": False, "withdrawals_enabled": False,
    }


@router.post("/live/emergency-stop")
async def live_emergency_stop(
    reason: str = "Manuellt live-nödstopp",
    x_trade_control_token: str | None = Header(default=None),
):
    """Persist a durable stop that prevents future live worker ticks."""
    _control_guard(x_trade_control_token)
    try:
        state, revision = load_or_create_live_state()
        state["enabled"] = False
        state["emergency_stop"] = True
        state["stop_reason"] = str(reason or "Manuellt live-nödstopp")[:240]
        worker = dict(state.get("worker") or {})
        worker.update({"status": "emergency_stopped", "last_error": state["stop_reason"]})
        state["worker"] = worker
        next_revision = save_live_state(state, revision)
    except LiveStoreError as exc:
        raise HTTPException(status_code=503, detail="Livejournalens nödstopp kunde inte sparas.") from exc
    return {
        "ok": True, "live_enabled": False, "emergency_stop": True,
        "revision": next_revision, "open_exchange_orders_cancelled": False,
        "withdrawals_enabled": False,
    }


@router.post("/live/preflight")
async def live_preflight(
    x_trade_control_token: str | None = Header(default=None),
):
    """Check Kraken credentials, permissions, EUR balance and open orders only."""
    _control_guard(x_trade_control_token)
    try:
        fx = fetch_eur_sek_rate()
        result = run_read_only_preflight(Decimal(str(fx["rate"])))
        result["fx_reference"] = {
            "date": fx.get("date"),
            "source": fx.get("source"),
            "age_days": fx.get("age_days"),
        }
        result["orders_enabled"] = False
        result["withdrawals_enabled"] = False
        return result
    except (StrategyDataError, KrakenPrivateAPIError) as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.post("/live/validate-order")
async def live_validate_order(
    x_trade_control_token: str | None = Header(default=None),
):
    """Validate one bounded EUR spot limit order at Kraken; never submit it."""
    _control_guard(x_trade_control_token)
    try:
        fx = fetch_eur_sek_rate()
        rate = Decimal(str(fx["rate"]))
        account = run_read_only_preflight(rate)
        if not account.get("open_orders_clear"):
            raise HTTPException(
                status_code=409,
                detail="Det finns redan öppna Kraken-order. De måste granskas innan ordervalidering.",
            )
        markets = scan_markets(quote="EUR", limit=100).get("markets", [])
        radar = rank_opportunities(
            markets,
            equity_sek=float(account["eur_balance"]) * float(rate),
            eur_sek=float(rate),
            limit=10,
        )
        market_by_symbol = {
            str(row.get("symbol", "")).upper(): row for row in markets
        }
        # The 200 SEK ceiling includes estimated fee and slippage reserves.
        total_cost_factor = Decimal("1.004") * Decimal("1.0015")
        # Validation sizing follows all currently available EUR on Kraken;
        # no fixed 200 SEK ceiling remains.
        budget_eur = Decimal(str(account["eur_balance"])) / total_cost_factor
        for candidate in radar.get("candidates", []):
            row = market_by_symbol.get(str(candidate.get("symbol", "")).upper())
            if not row:
                continue
            try:
                pair = str(row["api_pair"]).strip().upper()
                ask = Decimal(str(row["ask"]))
                price_decimals = max(0, min(10, int(row.get("price_decimals", 8))))
                lot_decimals = max(0, min(10, int(row.get("lot_decimals", 8))))
                price_quantum = Decimal("1").scaleb(-price_decimals)
                volume_quantum = Decimal("1").scaleb(-lot_decimals)
                price = ask.quantize(price_quantum, rounding=ROUND_DOWN)
                volume = (budget_eur / price).quantize(
                    volume_quantum, rounding=ROUND_DOWN
                )
                min_qty = Decimal(str(row.get("min_order_qty") or 0))
                min_cost = Decimal(str(row.get("min_cost_quote") or 0))
            except (KeyError, TypeError, ValueError, ArithmeticError):
                continue
            notional = volume * price
            if price <= 0 or volume < min_qty or notional < min_cost or notional <= 0:
                continue
            validation = validate_limit_order(
                pair=pair, side="buy", volume=volume, price=price
            )
            validation.update({
                "candidate": candidate,
                "budget_policy": "all_available_kraken_eur_balance",
                "estimated_notional_eur": str(notional.quantize(Decimal("0.01"))),
                "estimated_notional_sek": str(
                    (notional * rate).quantize(Decimal("0.01"))
                ),
                "fee_and_slippage_reserve": "0.5506%",
                "fx_reference": {
                    "rate": str(rate),
                    "date": fx.get("date"),
                    "source": fx.get("source"),
                },
                "orders_enabled": False,
                "withdrawals_enabled": False,
            })
            return validation
        raise HTTPException(
            status_code=409,
            detail="Ingen bevakad EUR-marknad klarar Krakens minsta orderkrav inom tillgängligt EUR-saldo.",
        )
    except HTTPException:
        raise
    except (StrategyDataError, KrakenPublicAPIError, KrakenPrivateAPIError) as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except (TypeError, ValueError, KeyError) as exc:
        raise HTTPException(
            status_code=503,
            detail="Trade AI kunde inte beräkna en order som håller sig inom riskgränsen.",
        ) from exc
