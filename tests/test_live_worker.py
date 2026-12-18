"""Safety and accounting tests for autonomous live worker."""
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import patch

from trading import live_worker


class LiveWorkerTests(unittest.TestCase):
    def setUp(self):
        self.state = {
            "enabled": True,
            "emergency_stop": False,
            "cash_sek": "200.00",
            "positions": {},
            "trades": [],
            "realized_pnl_sek": "0.00",
            "applied_order_ids": [],
            "risk": {
                "max_drawdown_pct": "0.10",
                "max_open_positions": 3,
                "fee_rate": "0.0040",
                "slippage_rate": "0.0015",
            },
            "peak_equity_sek": "200.00",
            "day_key": None,
            "day_start_equity_sek": "200.00",
            "worker": {},
        }
        # Live-worker unit tests must never contact the production Supabase journal.
        self.trade_journal_patcher = patch.object(live_worker, "record_trade_event")
        self.trade_journal_patcher.start()
        self.addCleanup(self.trade_journal_patcher.stop)

    def test_shadow_research_retries_stale_no_candidates_with_fresh_candles(self):
        now = datetime.now(timezone.utc)
        candles = [
            {"timestamp": 1_700_000_000 + index * 300, "close": 100.0 + index}
            for index in range(80)
        ]
        worker = {
            "last_momentum_shadow_research_at": (now - timedelta(minutes=5)).isoformat(),
            "last_momentum_shadow_research": {
                "status": "no_candidates", "pairs": [],
            },
        }
        research_result = {
            "mode": "paper_shadow_research_only",
            "execution_enabled": False,
            "orders_enabled": False,
            "withdrawals_enabled": False,
        }
        with patch.object(
            live_worker, "run_momentum_shadow_research",
            return_value=research_result,
        ) as research:
            result = live_worker._maybe_run_momentum_shadow_research(
                worker,
                [{"symbol": "TEST/EUR", "blockers": ["momentum_waiting"]}],
                {"TEST/EUR": candles},
                {"TEST/EUR": 0.1},
                {"fee_rate": "0.01", "slippage_rate": "0.0015"},
                now,
            )
        self.assertEqual(research.call_count, 2)
        self.assertEqual(research.call_args_list[0].kwargs["fee_rate"], 0.01)
        self.assertEqual(research.call_args_list[1].kwargs["fee_rate"], 0.008)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["pairs"][0]["historical_fee_sensitivity"]["fee_rate_per_side"], 0.008)
        self.assertFalse(result["pairs"][0]["historical_fee_sensitivity"]["orders_enabled"])
        self.assertEqual(len(result["pairs"]), 1)
        self.assertEqual(worker["last_momentum_shadow_research_at"], now.isoformat())

    def test_completed_shadow_research_keeps_hourly_interval(self):
        now = datetime.now(timezone.utc)
        worker = {
            "last_momentum_shadow_research_at": (now - timedelta(minutes=5)).isoformat(),
            "last_momentum_shadow_research": {
                "status": "completed", "pairs": [{"symbol": "TEST/EUR"}],
            },
        }
        with patch.object(live_worker, "run_momentum_shadow_research") as research:
            result = live_worker._maybe_run_momentum_shadow_research(
                worker,
                [{"symbol": "TEST/EUR", "blockers": ["momentum_waiting"]}],
                {"TEST/EUR": [{"timestamp": 1_700_000_000, "close": 100.0}]},
                {"TEST/EUR": 0.1},
                {"fee_rate": "0.01", "slippage_rate": "0.0015"},
                now,
            )
        research.assert_not_called()
        self.assertEqual(result["status"], "completed")

    def test_shadow_research_covers_up_to_ten_best_scanned_markets(self):
        now = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)
        worker = {}
        checks = [
            {
                "symbol": f"COIN{index}/EUR",
                "blockers": ["momentum"] * (index % 3),
                "momentum_metrics": {"momentum_12_pct": float(index)},
            }
            for index in range(12)
        ]
        candles = {
            row["symbol"]: [{"timestamp": 1_700_000_000, "close": 100.0}]
            for row in checks
        }
        research_result = {
            "mode": "paper_shadow_research_only",
            "execution_enabled": False,
            "orders_enabled": False,
            "withdrawals_enabled": False,
        }
        with patch.object(
            live_worker, "run_momentum_shadow_research",
            return_value=research_result,
        ) as run_research:
            result = live_worker._maybe_run_momentum_shadow_research(
                worker, checks, candles, {}, {"fee_rate": 0.01}, now,
            )
        self.assertEqual(len(result["pairs"]), 10)
        self.assertEqual(run_research.call_count, 20)
        self.assertEqual(
            [call.kwargs["fee_rate"] for call in run_research.call_args_list[:2]],
            [0.01, 0.008],
        )
        self.assertTrue(all(
            row["historical_fee_sensitivity"]["orders_enabled"] is False
            for row in result["pairs"]
        ))
        self.assertNotIn("COIN2/EUR", [row["symbol"] for row in result["pairs"]])
        self.assertNotIn("COIN5/EUR", [row["symbol"] for row in result["pairs"]])
        self.assertFalse(result["orders_enabled"])
        self.assertFalse(result["execution_enabled"])

    def test_minimum_buy_budget_excludes_held_pairs_and_reserves_execution_costs(self):
        markets = [
            {
                "symbol": "HELD/EUR", "ask": "0.50",
                "min_order_qty": "1", "min_cost_quote": "0.50",
            },
            {
                "symbol": "NEW/EUR", "ask": "0.50",
                "min_order_qty": "2", "min_cost_quote": "1.50",
            },
        ]
        required = live_worker._minimum_buy_budget_eur(
            markets, {"HELD/EUR"},
            fee_rate=Decimal("0.004"),
            slippage_rate=Decimal("0.0015"),
        )
        self.assertEqual(required, Decimal("1.515750"))
        self.assertIsNone(live_worker._minimum_buy_budget_eur(
            markets[:1], {"HELD/EUR"},
            fee_rate=Decimal("0.004"),
            slippage_rate=Decimal("0.0015"),
        ))

    def test_untradeable_dust_does_not_consume_open_position_slots(self):
        positions = {
            "BNB/EUR": {"quantity": "0.00000005"},
            "ETH/EUR": {"quantity": "0.0000002383"},
            "INJ/EUR": {"quantity": "0.0000066883"},
            "TAO/EUR": {"quantity": "0.00000885"},
            "AVAX/EUR": {"quantity": "0.0000056822"},
            "NEAR/EUR": {"quantity": "0.00001186"},
        }
        markets = [
            {"symbol": "BNB/EUR", "bid": "600", "min_order_qty": "0.01", "min_cost_quote": "0.45"},
            {"symbol": "ETH/EUR", "bid": "3000", "min_order_qty": "0.002", "min_cost_quote": "0.45"},
            {"symbol": "INJ/EUR", "bid": "10", "min_order_qty": "0.8", "min_cost_quote": "0.45"},
            {"symbol": "TAO/EUR", "bid": "300", "min_order_qty": "0.001", "min_cost_quote": "0.45"},
            {"symbol": "AVAX/EUR", "bid": "20", "min_order_qty": "0.01", "min_cost_quote": "0.45"},
            {"symbol": "NEAR/EUR", "bid": "2", "min_order_qty": "1", "min_cost_quote": "0.45"},
        ]
        original = {key: dict(value) for key, value in positions.items()}

        counts = live_worker._position_slot_counts(positions, markets)

        self.assertEqual(counts["active_position_count"], 0)
        self.assertEqual(counts["untradeable_residual_count"], 6)
        self.assertEqual(counts["unknown_position_count"], 0)
        self.assertEqual(positions, original)

    def test_untradeable_dust_is_not_an_active_position_for_reentry(self):
        dust = {"quantity": "0.0000002383", "base_asset": "XETH"}
        market = {
            "symbol": "ETH/EUR", "bid": "3000",
            "min_order_qty": "0.002", "min_cost_quote": "0.45",
        }
        self.assertFalse(live_worker._position_is_tradeable(dust, market))
        tradeable = {"quantity": "0.01", "base_asset": "XETH"}
        self.assertTrue(live_worker._position_is_tradeable(tradeable, market))
        self.assertIsNone(live_worker._position_is_tradeable(dust, None))

    def test_three_tradeable_positions_fill_all_open_position_slots(self):
        positions = {
            "BTC/EUR": {"quantity": "0.01"},
            "ETH/EUR": {"quantity": "0.02"},
            "SOL/EUR": {"quantity": "1.5"},
        }
        markets = [
            {"symbol": "BTC/EUR", "bid": "50000", "min_order_qty": "0.0001", "min_cost_quote": "0.45"},
            {"symbol": "ETH/EUR", "bid": "3000", "min_order_qty": "0.002", "min_cost_quote": "0.45"},
            {"symbol": "SOL/EUR", "bid": "100", "min_order_qty": "0.01", "min_cost_quote": "0.45"},
        ]

        counts = live_worker._position_slot_counts(positions, markets)

        self.assertEqual(counts, {
            "active_position_count": 3,
            "untradeable_residual_count": 0,
            "unknown_position_count": 0,
        })
        self.assertGreaterEqual(counts["active_position_count"], live_worker.MAX_OPEN_POSITIONS)

    def test_quantity_meeting_minimum_but_quote_value_below_minimum_is_residual(self):
        positions = {"SMALL/EUR": {"quantity": "0.1"}}
        markets = [{
            "symbol": "SMALL/EUR",
            "bid": "1",
            "min_order_qty": "0.01",
            "min_cost_quote": "0.45",
        }]

        counts = live_worker._position_slot_counts(positions, markets)

        self.assertEqual(counts, {
            "active_position_count": 0,
            "untradeable_residual_count": 1,
            "unknown_position_count": 0,
        })

    def test_sell_buffer_is_included_when_checking_quote_minimum(self):
        positions = {"EDGE/EUR": {"quantity": "1"}}
        markets = [{
            "symbol": "EDGE/EUR",
            "bid": "0.452",
            "min_order_qty": "0.1",
            "min_cost_quote": "0.45",
        }]

        # The raw bid is above the quote minimum, but the conservative IOC
        # sell limit is below it, so this residual must not consume a slot.
        counts = live_worker._position_slot_counts(positions, markets)

        self.assertEqual(counts, {
            "active_position_count": 0,
            "untradeable_residual_count": 1,
            "unknown_position_count": 0,
        })

    def test_unknown_market_minimum_or_pending_order_fails_closed(self):
        positions = {
            "MISSING/EUR": {"quantity": "1"},
            "BADPRICE/EUR": {"quantity": "1"},
            "MISSING_MINIMUM/EUR": {"quantity": "1"},
            "PENDING/EUR": {"quantity": "0.000001"},
        }
        markets = [
            {"symbol": "BADPRICE/EUR", "bid": "0", "min_order_qty": "1", "min_cost_quote": "0.45"},
            {"symbol": "MISSING_MINIMUM/EUR", "bid": "10"},
            {"symbol": "PENDING/EUR", "bid": "10", "min_order_qty": "1", "min_cost_quote": "0.45"},
        ]

        counts = live_worker._position_slot_counts(
            positions, markets, pending_symbols={"PENDING/EUR"}
        )

        self.assertEqual(counts["active_position_count"], 4)
        self.assertEqual(counts["untradeable_residual_count"], 0)
        self.assertEqual(counts["unknown_position_count"], 4)
        self.assertEqual(len(positions), 4)

    def test_exchange_zero_balance_removes_stale_position_without_fabricating_pnl(self):
        positions = {
            "ETH/EUR": {"base_asset": "ETH", "quantity": "0.01"},
            "LINK/EUR": {"base_asset": "LINK", "quantity": "2"},
        }
        reconciled, removed = live_worker._remove_positions_absent_from_exchange(
            positions, {"ETH": "0", "LINK": "2"}
        )
        self.assertEqual(removed, ["ETH/EUR"])
        self.assertEqual(set(reconciled), {"LINK/EUR"})

    def test_exchange_zero_balance_does_not_remove_position_with_pending_order(self):
        positions = {"ETH/EUR": {"base_asset": "ETH", "quantity": "0.01"}}
        reconciled, removed = live_worker._remove_positions_absent_from_exchange(
            positions, {"ETH": "0"}, pending_symbols={"ETH/EUR"}
        )
        self.assertEqual(removed, [])
        self.assertIn("ETH/EUR", reconciled)

    def test_missing_eur_market_uses_usd_converted_account_mark_when_available(self):
        positions = {
            "TOKEN/EUR": {"base_asset": "TOKEN", "quantity": "2"},
        }
        markets = {
            "ETH/EUR": {"last": "100"},
        }
        valuation = {
            "assets": [{"asset": "TOKEN", "price_eur": 5.0}],
            "unpriced_assets": [],
            "valuation_complete": True,
        }
        with patch.object(
            live_worker, "value_account_balances", return_value=valuation
        ) as account_value:
            marks, missing, unpriced = live_worker._build_position_marks(
                positions, markets, {"TOKEN": "2"}, Decimal("11")
            )
        account_value.assert_called_once_with({"TOKEN": "2"}, 11.0)
        self.assertEqual(marks["ETH/EUR"], Decimal("1100"))
        self.assertEqual(marks["TOKEN/EUR"], Decimal("55"))
        self.assertEqual(missing, ["TOKEN/EUR"])
        self.assertEqual(unpriced, [])

    def test_missing_eur_market_without_fallback_price_is_reported_unpriced(self):
        positions = {
            "TOKEN/EUR": {"base_asset": "TOKEN", "quantity": "2"},
        }
        with patch.object(
            live_worker, "value_account_balances",
            return_value={"assets": [], "unpriced_assets": [{"asset": "TOKEN"}]},
        ):
            marks, missing, unpriced = live_worker._build_position_marks(
                positions, {}, {"TOKEN": "2"}, Decimal("11")
            )
        self.assertEqual(marks, {})
        self.assertEqual(missing, ["TOKEN/EUR"])
        self.assertEqual(unpriced, ["TOKEN/EUR"])

    def test_direct_eur_market_mark_does_not_need_secondary_account_valuation(self):
        positions = {
            "ETH/EUR": {"base_asset": "ETH", "quantity": "1"},
        }
        with patch.object(live_worker, "value_account_balances") as account_value:
            marks, missing, unpriced = live_worker._build_position_marks(
                positions, {"ETH/EUR": {"last": "2000"}}, {"ETH": "1"},
                Decimal("11"),
            )
        account_value.assert_not_called()
        self.assertEqual(marks["ETH/EUR"], Decimal("22000"))
        self.assertEqual(missing, [])
        self.assertEqual(unpriced, [])

    def test_live_entry_requires_extra_hourly_cost_edge(self):
        # 12 intervals at 0.10 each produce about 1.2% momentum,
        # below the relaxed 1.5% live-only threshold.
        weak = [{"close": 100.0 + i * 0.10} for i in range(13)]
        strong = [{"close": 100.0 + i * 0.25} for i in range(13)]
        self.assertFalse(live_worker._live_entry_has_cost_edge(weak))
        self.assertTrue(live_worker._live_entry_has_cost_edge(strong))
        self.assertFalse(live_worker._live_entry_has_cost_edge(strong[:12]))

    def test_loss_reentry_cooldown_blocks_only_until_expiry(self):
        from datetime import datetime, timezone, timedelta
        state = {"symbol_loss_cooldowns": {
            "INJ/EUR": "2026-12-04T13:00:00+00:00"
        }}
        now = datetime(2026, 12, 4, 12, 30, tzinfo=timezone.utc)
        self.assertTrue(live_worker._loss_reentry_cooldown_active(state, "INJ/EUR", now))
        self.assertFalse(live_worker._loss_reentry_cooldown_active(
            state, "INJ/EUR", now + timedelta(minutes=31)
        ))
        self.assertFalse(live_worker._loss_reentry_cooldown_active(state, "ETH/EUR", now))

    def test_profitable_full_exit_sets_short_reentry_cooldown(self):
        self.state["cash_sek"] = "100.00"
        self.state["positions"] = {
            "ETH/EUR": {
                "quantity": "2", "cost_basis_sek": "50",
                "base_asset": "ETH",
            }
        }
        intent = {
            "client_order_id": "c" * 32,
            "pair_symbol": "ETH/EUR",
            "side": "sell",
            "updated_at": "2026-12-04T12:00:00+00:00",
            "exchange_result": {
                "vol_exec": "2", "cost": "12", "fee": "0.05",
            },
        }
        updated = live_worker._apply_intent_fill(self.state, intent, Decimal("11"))
        self.assertEqual(
            updated["symbol_reentry_cooldowns"]["ETH/EUR"],
            "2026-12-04T12:20:00+00:00",
        )
        self.assertFalse(updated.get("symbol_loss_cooldowns"))
        self.assertGreater(Decimal(updated["realized_pnl_sek"]), Decimal("0"))

    def test_verified_loss_sale_sets_one_hour_symbol_cooldown(self):
        self.state["cash_sek"] = "100.00"
        self.state["positions"] = {
            "INJ/EUR": {
                "quantity": "2", "cost_basis_sek": "60",
                "base_asset": "INJ",
            }
        }
        intent = {
            "client_order_id": "d" * 32,
            "pair_symbol": "INJ/EUR",
            "side": "sell",
            "updated_at": "2026-12-04T12:00:00+00:00",
            "exchange_result": {
                "vol_exec": "2", "cost": "10", "fee": "0.04",
            },
        }
        updated = live_worker._apply_intent_fill(self.state, intent, Decimal("11"))
        self.assertEqual(
            updated["symbol_loss_cooldowns"]["INJ/EUR"],
            "2026-12-04T13:00:00+00:00",
        )
        self.assertLess(Decimal(updated["realized_pnl_sek"]), Decimal("0"))

    def test_partial_loss_sale_reduces_position_and_keeps_loss_cooldown(self):
        self.state["cash_sek"] = "100.00"
        self.state["positions"] = {
            "INJ/EUR": {
                "quantity": "2", "cost_basis_sek": "60",
                "base_asset": "INJ",
            }
        }
        intent = {
            "client_order_id": "e" * 32,
            "pair_symbol": "INJ/EUR",
            "side": "sell",
            "updated_at": "2026-12-04T12:00:00+00:00",
            "exchange_result": {
                "vol_exec": "1", "cost": "5", "fee": "0.02",
            },
        }
        updated = live_worker._apply_intent_fill(self.state, intent, Decimal("11"))
        self.assertEqual(updated["positions"]["INJ/EUR"]["quantity"], "1")
        self.assertEqual(
            updated["symbol_loss_cooldowns"]["INJ/EUR"],
            "2026-12-04T13:00:00+00:00",
        )
        self.assertNotIn("INJ/EUR", updated.get("symbol_reentry_cooldowns", {}))

    def test_stale_daily_loss_flags_are_removed_without_changing_risk(self):
        state = {
            "enabled": True,
            "risk": {"max_drawdown_pct": "0.10", "fee_rate": "0.0100"},
            "buy_blocked_reason": "old root flag",
            "worker": {
                "buy_blocked_reason": "Dagens förlustgräns på 2 procent är nådd.",
                "buy_blocked_day_key": "2026-12-06",
                "daily_loss_review": True,
                "daily_loss_review_reason": "old 2% message",
                "monitor_only": True,
                "last_buying_enabled": True,
                "last_selling_enabled": True,
            },
        }
        changed = live_worker._clear_legacy_daily_loss_flags(state)
        self.assertTrue(changed)
        self.assertNotIn("buy_blocked_reason", state)
        for key in (
            "buy_blocked_reason", "buy_blocked_day_key",
            "daily_loss_review", "daily_loss_review_reason",
        ):
            self.assertNotIn(key, state["worker"])
        self.assertTrue(state["worker"]["monitor_only"])
        self.assertTrue(state["worker"]["last_buying_enabled"])
        self.assertTrue(state["worker"]["last_selling_enabled"])
        self.assertEqual(state["risk"]["max_drawdown_pct"], "0.10")
        self.assertEqual(state["risk"]["fee_rate"], "0.0100")

    def test_sell_only_mode_is_explicit_and_disables_buying(self):
        state = dict(self.state)
        state["sell_only_mode"] = True
        self.assertTrue(state["sell_only_mode"])
        self.assertFalse(live_worker._buying_allowed(state))
        self.assertTrue(bool(state.get("last_selling_enabled", True)))
        state["sell_only_mode"] = False
        self.assertTrue(live_worker._buying_allowed(state))

    def test_held_positions_remain_monitored_even_with_wide_spread_or_low_turnover(self):
        self.assertTrue(live_worker._market_is_monitorable(Decimal("1.2"), Decimal("100"), True))
        self.assertFalse(live_worker._market_is_monitorable(Decimal("1.2"), Decimal("100"), False))
        self.assertFalse(live_worker._market_is_monitorable(Decimal("0.1"), Decimal("100"), False))

    def test_fee_checked_profit_exit_can_use_wider_live_spread(self):
        self.assertTrue(live_worker._sell_spread_allowed(Decimal("1.03"), profitable_exit=True))
        self.assertTrue(live_worker._sell_spread_allowed(Decimal("1.25"), profitable_exit=True))
        self.assertFalse(live_worker._sell_spread_allowed(Decimal("1.26"), profitable_exit=True))
        self.assertFalse(live_worker._sell_spread_allowed(Decimal("1.03")))
        self.assertTrue(live_worker._sell_spread_allowed(Decimal("0.99")))

    def test_sell_order_minimum_is_checked_before_exchange_validation(self):
        market = {"min_order_qty": "0.01", "min_cost_quote": "2.0"}
        self.assertTrue(live_worker._below_exchange_minimum(Decimal("0.001"), Decimal("100"), market))
        self.assertTrue(live_worker._below_exchange_minimum(Decimal("1"), Decimal("1"), market))
        self.assertFalse(live_worker._below_exchange_minimum(Decimal("1"), Decimal("3"), market))

    def test_sell_minimum_blocker_explains_locked_residual_without_changing_quantity(self):
        market = {"min_order_qty": "0.01", "min_cost_quote": "0.2"}
        blocker = live_worker._sell_minimum_blocker(
            Decimal("0.005"), Decimal("100"), market
        )
        self.assertEqual(blocker["quantity"], "0.005")
        self.assertEqual(blocker["minimum_quantity"], "0.01")
        self.assertEqual(blocker["reason"], "min_order_qty")

    def test_kraken_region_restriction_parser_only_accepts_explicit_asset_error(self):
        self.assertEqual(
            live_worker._restricted_asset_from_kraken_error(
                "Kraken API: EAccount:Invalid permissions:BASED trading restricted for SE."
            ),
            "BASED",
        )
        self.assertIsNone(
            live_worker._restricted_asset_from_kraken_error(
                "Kraken API: EAccount:Invalid permissions:Insufficient funds"
            )
        )
        self.assertIsNone(
            live_worker._restricted_asset_from_kraken_error(
                "Kraken privat API kunde inte verifieras (TimeoutError)."
            )
        )

    def test_region_restricted_asset_error_recovers_only_that_market(self):
        state = dict(self.state)
        state["enabled"] = False
        state["emergency_stop"] = True
        state["stop_reason"] = (
            "Kraken API: EAccount:Invalid permissions:BASED trading restricted for SE."
        )

        def save(updated, revision):
            return revision + 1

        with (
            patch.dict("os.environ", {"TRADE_LIVE_ENABLED": "true"}),
            patch.object(live_worker, "load_or_create_live_state", return_value=(state, 1)),
            patch.object(live_worker, "_acquire_lease", side_effect=lambda s, r, n: (s, r + 1, "lease")),
            patch.object(live_worker, "fetch_eur_sek_rate", return_value={
                "rate": 11.0, "age_days": 0, "date": "2026-11-29",
            }),
            patch.object(live_worker, "run_read_only_preflight", return_value={
                "connected": True, "open_orders_clear": True,
            }),
            patch.object(live_worker, "get_account_balances", return_value={"ZEUR": "10"}),
            patch.object(live_worker, "list_unapplied_order_intents", return_value=[]),
            patch.object(live_worker, "scan_markets", return_value={"markets": []}),
            patch.object(live_worker, "rank_opportunities", return_value={"candidates": []}),
            patch.object(live_worker, "build_news_radar", return_value={
                "headlines": [], "status": "no_fresh_matched_headlines",
                "headline_count": 0, "feeds": [],
            }),
            patch.object(live_worker, "_select_watchlist", return_value=(set(), 0)),
            patch.object(live_worker, "save_live_state", side_effect=save),
        ):
            result = live_worker.run_live_tick()

        self.assertTrue(result["ok"], result)
        self.assertEqual(result["status"], "running")
        self.assertTrue(state["enabled"])
        self.assertFalse(state["emergency_stop"])
        self.assertIsNone(state["stop_reason"])
        self.assertEqual(state["worker"]["region_restricted_assets"], ["BASED"])
        self.assertTrue(result["buying_enabled"])
        self.assertTrue(result["selling_enabled"])

    def test_fx_emergency_stop_requires_manual_reenable(self):
        state = dict(self.state)
        state["enabled"] = False
        state["emergency_stop"] = True
        state["stop_reason"] = "EUR/SEK-kursen kunde inte hämtas."

        with (
            patch.dict("os.environ", {"TRADE_LIVE_ENABLED": "true"}),
            patch.object(live_worker, "load_or_create_live_state", return_value=(state, 10)),
            patch.object(live_worker, "fetch_eur_sek_rate", return_value={
                "rate": 11.0, "age_days": 0, "date": "2026-12-01",
            }),
            patch.object(live_worker, "scan_markets", return_value={"markets": [], "markets_found": 0}),
            patch.object(live_worker, "build_news_radar", return_value={
                "status": "available", "headline_count": 0, "headlines": [],
            }),
            patch.object(live_worker, "save_live_state", side_effect=lambda s, r: r + 1),
        ):
            result = live_worker.run_live_tick()

        self.assertTrue(result["ok"])
        self.assertEqual(result["status"], "monitor_only_emergency_stopped")
        self.assertTrue(result["monitor_only"])
        self.assertFalse(state["enabled"])
        self.assertTrue(state["emergency_stop"])
        self.assertEqual(state["stop_reason"], "EUR/SEK-kursen kunde inte hämtas.")
        self.assertFalse(result["orders_enabled"])
        self.assertFalse(result["buying_enabled"])
        self.assertFalse(result["selling_enabled"])
        self.assertTrue(state["worker"]["monitor_only"])
        self.assertEqual(state["worker"]["last_blocker"], "manual_emergency_stop_monitor_only")

    def test_monitor_only_scans_held_positions_for_sell_signals_without_orders(self):
        state = dict(self.state)
        state["enabled"] = False
        state["emergency_stop"] = True
        state["stop_reason"] = "Manuell säkerhetsspärr."
        state["positions"] = {
            "LINK/EUR": {
                "quantity": "1.5", "cost_basis_sek": "100",
                "base_asset": "LINK", "opened_at": "2026-11-30T00:00:00+00:00",
            }
        }
        market = {
            "symbol": "LINK/EUR", "api_pair": "LINKEUR",
            "base_asset": "LINK", "bid": 12.0, "last": 12.1,
            "min_order_qty": 0.01, "min_cost_quote": 1.0,
        }
        candles = [{"timestamp": 1000 + i * 300, "close": 12.0} for i in range(40)]
        with (
            patch.dict("os.environ", {"TRADE_LIVE_ENABLED": "true"}),
            patch.object(live_worker, "load_or_create_live_state", return_value=(state, 5)),
            patch.object(live_worker, "fetch_eur_sek_rate", return_value={"rate": 11.2}),
            patch.object(live_worker, "scan_markets", return_value={
                "markets": [market], "markets_found": 1,
            }),
            patch.object(live_worker, "fetch_ohlc_candles", return_value={"candles": candles}),
            patch.object(live_worker, "_cross_signal", return_value=(False, True)),
            patch.object(live_worker, "_momentum_exit_signal", return_value=False),
            patch.object(live_worker, "should_take_profit_exit", return_value=False),
            patch.object(live_worker, "build_news_radar", return_value={
                "status": "available", "headline_count": 0, "headlines": [],
            }),
            patch.object(live_worker, "rank_opportunities", return_value={"candidates": []}),
            patch.object(live_worker, "save_live_state", side_effect=lambda current, revision: revision + 1),
            patch.object(live_worker, "execute_journaled_limit_order") as execute,
        ):
            result = live_worker.run_live_tick()

        self.assertEqual(result["status"], "monitor_only_emergency_stopped")
        self.assertTrue(result["monitor_only"])
        self.assertEqual(state["worker"]["last_monitor_positions_scanned"], 1)
        # A weak crossover alone is not a liquidation signal.
        self.assertEqual(state["worker"]["last_monitor_sell_signals"], [])
        self.assertFalse(state["enabled"])
        self.assertTrue(state["emergency_stop"])
        self.assertFalse(result["orders_enabled"])
        self.assertFalse(result["selling_enabled"])
        execute.assert_not_called()

    def test_confirmed_buy_fill_updates_live_cash_and_cost_basis(self):
        intent = {
            "client_order_id": "a" * 32,
            "pair_symbol": "LINK/EUR",
            "base_asset": "LINK",
            "side": "buy",
            "exchange_result": {
                "vol_exec": "2", "cost": "10", "fee": "0.04",
            },
        }
        updated = live_worker._apply_intent_fill(
            self.state, intent, Decimal("11")
        )
        self.assertEqual(updated["cash_sek"], "89.56")
        self.assertEqual(updated["positions"]["LINK/EUR"]["quantity"], "2")
        self.assertEqual(updated["positions"]["LINK/EUR"]["cost_basis_sek"], "55.22")
        self.assertIn("a" * 32, updated["applied_order_ids"])

    def test_buy_merges_into_dust_and_restarts_position_hold_clock(self):
        self.state["cash_sek"] = "1000.00"
        self.state["positions"] = {
            "ETH/EUR": {
                "quantity": "0.00000023",
                "cost_basis_sek": "1381.05",
                "base_asset": "XETH",
                "opened_at": "2026-12-08T02:24:02+00:00",
                "basis_estimated": True,
                "reconciled_from_kraken_balance": True,
            }
        }
        intent = {
            "client_order_id": "h" * 32,
            "pair_symbol": "ETH/EUR",
            "base_asset": "XETH",
            "side": "buy",
            "updated_at": "2026-12-14T05:10:00+00:00",
            "exchange_result": {
                "vol_exec": "0.01", "cost": "0.30", "fee": "0.003",
            },
        }
        updated = live_worker._apply_intent_fill(
            self.state, intent, Decimal("11")
        )
        position = updated["positions"]["ETH/EUR"]
        self.assertEqual(position["quantity"], "0.01000023")
        self.assertEqual(position["opened_at"], intent["updated_at"])
        self.assertTrue(position["basis_estimated"])
        self.assertTrue(position["reconciled_from_kraken_balance"])

    def test_confirmed_buy_reconciliation_uses_actual_exchange_cash_not_stale_ledger(self):
        state = dict(self.state)
        state["cash_sek"] = "212.85"
        intent = {
            "client_order_id": "f" * 32,
            "pair_symbol": "ALGO/EUR",
            "base_asset": "ALGO",
            "side": "buy",
            "exchange_result": {
                "vol_exec": "254.25583355",
                "cost": "18.896294",
                "fee": "0.151170",
            },
        }
        updated = live_worker._apply_intent_fill(
            state, intent, Decimal("11.2025"),
            exchange_cash_sek=Decimal("1.00"),
        )
        self.assertEqual(updated["cash_sek"], "1.00")
        self.assertEqual(
            updated["positions"]["ALGO/EUR"]["quantity"], "254.25583355"
        )
        self.assertEqual(len(updated["trades"]), 1)

    def test_confirmed_sell_fill_updates_realized_profit(self):
        self.state["cash_sek"] = "100.00"
        self.state["positions"] = {
            "LINK/EUR": {
                "quantity": "2", "cost_basis_sek": "55.22", "base_asset": "LINK"
            }
        }
        intent = {
            "client_order_id": "b" * 32,
            "pair_symbol": "LINK/EUR",
            "side": "sell",
            "exchange_result": {
                "vol_exec": "2", "cost": "12", "fee": "0.05",
            },
        }
        updated = live_worker._apply_intent_fill(
            self.state, intent, Decimal("11")
        )
        self.assertEqual(updated["cash_sek"], "231.45")
        self.assertEqual(updated["positions"], {})
        self.assertEqual(updated["realized_pnl_sek"], "21.01")

    def test_sell_of_imported_holding_does_not_fabricate_realized_pnl(self):
        self.state["cash_sek"] = "1.00"
        self.state["realized_pnl_sek"] = "7.50"
        self.state["positions"] = {
            "ALGO/EUR": {
                "quantity": "10",
                "cost_basis_sek": "0.80",
                "base_asset": "ALGO",
                "basis_estimated": True,
                "reconciled_from_kraken_balance": True,
            }
        }
        intent = {
            "client_order_id": "9" * 32,
            "pair_symbol": "ALGO/EUR",
            "side": "sell",
            "exchange_result": {
                "vol_exec": "10", "cost": "1.20", "fee": "0.01",
            },
        }
        updated = live_worker._apply_intent_fill(
            self.state, intent, Decimal("11")
        )
        self.assertEqual(updated["cash_sek"], "14.09")
        self.assertEqual(updated["positions"], {})
        self.assertEqual(updated["realized_pnl_sek"], "7.50")
        self.assertIsNone(updated["trades"][-1]["realized_pnl_sek"])
        self.assertEqual(
            updated["trades"][-1]["realized_pnl_status"],
            "unknown_estimated_acquisition_basis",
        )

    def test_fill_replay_is_idempotent(self):
        intent = {
            "client_order_id": "c" * 32,
            "pair_symbol": "LINK/EUR",
            "side": "buy",
            "exchange_result": {"vol_exec": "1", "cost": "5", "fee": "0.02"},
        }
        once = live_worker._apply_intent_fill(self.state, intent, Decimal("11"))
        twice = live_worker._apply_intent_fill(once, intent, Decimal("11"))
        self.assertEqual(twice["cash_sek"], once["cash_sek"])
        self.assertEqual(twice["positions"], once["positions"])
        self.assertEqual(len(twice["trades"]), 1)

    def test_unresolved_order_stays_pending_without_resubmission(self):
        row = {
            "client_order_id": "d" * 32,
            "status": "unknown",
        }
        with (
            patch.object(live_worker, "list_unapplied_order_intents", return_value=[row]),
            patch.object(live_worker, "reconcile_order_intent", return_value={
                "status": "unknown", "resubmit": False
            }) as reconcile,
        ):
            state, revision, result = live_worker._recover_unapplied(
                self.state, 1, Decimal("11")
            )
        self.assertEqual(result, "pending")
        self.assertEqual(revision, 1)
        self.assertIs(state, self.state)
        reconcile.assert_called_once()

    def test_active_lease_prevents_second_worker_from_running(self):
        from datetime import datetime, timedelta, timezone
        now = datetime.now(timezone.utc)
        self.state["worker"] = {
            "lease_id": "already-running",
            "lease_until": (now + timedelta(minutes=2)).isoformat(),
        }
        with patch.object(live_worker, "save_live_state") as save:
            state, revision, lease_id = live_worker._acquire_lease(self.state, 4, now)
        self.assertIsNone(lease_id)
        self.assertEqual(revision, 4)
        save.assert_not_called()

    def test_lease_acquisition_uses_revision_guarded_save(self):
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc)
        with patch.object(live_worker, "save_live_state", return_value=8) as save:
            state, revision, lease_id = live_worker._acquire_lease(self.state, 7, now)
        self.assertTrue(lease_id)
        self.assertEqual(revision, 8)
        self.assertEqual(state["worker"]["lease_id"], lease_id)
        save.assert_called_once()

    def test_live_tick_journals_one_approved_momentum_buy_and_books_fill(self):
        state = dict(self.state)
        # Even after a 20% portfolio drawdown, a valid rotation buy may use
        # free cash; total exposure remains capped by current marked equity.
        state["day_key"] = live_worker.datetime.now(live_worker.timezone.utc).date().isoformat()
        state["day_start_equity_sek"] = "410.00"
        state["peak_equity_sek"] = "500.00"
        market = {
            "symbol": "LINK/EUR", "api_pair": "LINKEUR",
            "base_asset": "LINK", "last": 10.0, "ask": 10.0, "bid": 9.99,
            "spread_pct": 0.10, "volume_24h_quote_est": 25000.0,
            "min_order_qty": 0.1, "min_cost_quote": 1.0,
            "price_decimals": 2, "lot_decimals": 4,
        }
        candles = [{"timestamp": 1000 + i * 3600, "close": 10.0} for i in range(40)]
        intent = {
            "client_order_id": "e" * 32,
            "pair_symbol": "LINK/EUR", "base_asset": "LINK", "side": "buy",
            "exchange_result": {"vol_exec": "1", "cost": "10", "fee": "0.04"},
        }
        saved = []
        def save(updated, revision):
            saved.append(dict(updated))
            return revision + 1
        with (
            patch.dict("os.environ", {"TRADE_LIVE_ENABLED": "true"}),
            patch.object(live_worker, "load_or_create_live_state", return_value=(state, 1)),
            patch.object(live_worker, "_acquire_lease", side_effect=lambda s, r, n: (s, r + 1, "lease")),
            patch.object(live_worker, "fetch_eur_sek_rate", return_value={
                "rate": 11.0, "age_days": 0, "date": "2026-11-26",
            }),
            patch.object(live_worker, "run_read_only_preflight", return_value={
                "connected": True, "open_orders_clear": True,
            }),
            patch.object(live_worker, "get_account_balances", side_effect=[
                {"ZEUR": "36.36"}, {"ZEUR": "26.32"},
            ]),
            patch.object(live_worker, "scan_markets", return_value={"markets": [market]}),
            patch.object(live_worker, "build_news_radar", return_value={"headlines": [], "status": "no_fresh_matched_headlines", "headline_count": 0, "feeds": []}),
            patch.object(live_worker, "fetch_ohlc_candles", return_value={"candles": candles}),
            patch.object(live_worker, "_cross_signal", return_value=(False, False)) as cross_signal,
            patch.object(live_worker, "_momentum_entry_signal", return_value=True) as momentum_signal,
            patch.object(live_worker, "_live_entry_has_cost_edge", return_value=True),
            patch.object(live_worker, "_select_watchlist", return_value=({"LINK/EUR"}, 0)),
            patch.object(live_worker, "list_unapplied_order_intents", return_value=[]),
            patch.object(live_worker, "get_open_orders", return_value={}) as open_orders,
            patch.object(live_worker, "validate_limit_order", return_value={"validated": True}) as validate,
            patch.object(live_worker, "execute_journaled_limit_order", side_effect=lambda **kwargs: (
                self.assertEqual(
                    state["worker"]["processed_candles"]["LINK/EUR"],
                    candles[-1]["timestamp"],
                ) or {
                    "status": "closed", "client_order_id": "e" * 32, "vol_exec": "1",
                }
            )) as execute,
            patch.object(live_worker, "get_order_intent", return_value=intent),
            patch.object(live_worker, "mark_order_ledger_applied") as mark,
            patch.object(live_worker, "save_live_state", side_effect=save),
        ):
            result = live_worker.run_live_tick()
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["status"], "running")
        execute.assert_called_once()
        cross_signal.assert_called_once_with(candles, after_timestamp=0)
        momentum_signal.assert_called_once_with(candles, after_timestamp=0)
        validate.assert_called_once()
        open_orders.assert_called_once()
        kwargs = execute.call_args.kwargs
        self.assertEqual(kwargs["pair"], "LINKEUR")
        self.assertEqual(kwargs["side"], "buy")
        # Buy IOC limit is deliberately marketable through the snapshot ask
        # by the configured 0.5% collar, not parked at a stale best ask.
        self.assertEqual(kwargs["price"], Decimal("10.05"))
        self.assertLessEqual(kwargs["volume"] * kwargs["price"] * Decimal("11"), Decimal("400"))
        mark.assert_called_once_with("e" * 32)
        self.assertEqual(state["positions"]["LINK/EUR"]["quantity"], "1")
        self.assertEqual(state["cash_sek"], "289.52")
        self.assertEqual(result["budget_available_eur"], "36.36")
        self.assertFalse(result["withdrawals_enabled"])
        self.assertTrue(result["buying_enabled"])
        self.assertTrue(result["selling_enabled"])
        self.assertNotIn("daily_loss_review", result)
        self.assertEqual(result["trading_mode"], "live_spot")

    def test_small_loss_and_cross_down_do_not_force_position_sale(self):
        state = dict(self.state)
        state["cash_sek"] = "1.16"
        state["peak_equity_sek"] = "250.00"
        state["day_start_equity_sek"] = "220.00"
        state["day_key"] = live_worker.datetime.now(live_worker.timezone.utc).date().isoformat()
        # Simulate the legacy automatic daily-loss stop currently stored in production.
        state["enabled"] = False
        state["emergency_stop"] = True
        state["stop_reason"] = "Dagens förlustgräns på 2 procent är nådd."
        state["positions"] = {
            "ALGO/EUR": {
                "quantity": "254.25583355",
                "cost_basis_sek": "0.8392303629",
                "base_asset": "ALGO",
            }
        }
        market = {
            "symbol": "ALGO/EUR", "api_pair": "ALGOEUR",
            "base_asset": "ALGO", "last": 0.074, "ask": 0.0741, "bid": 0.074,
            "spread_pct": 0.10, "volume_24h_quote_est": 25000.0,
            "min_order_qty": 1.0, "min_cost_quote": 1.0,
            "price_decimals": 5, "lot_decimals": 8,
        }
        candles = [{"timestamp": 1000 + i * 3600, "close": 0.074} for i in range(40)]
        intent = {
            "client_order_id": "f" * 32,
            "pair_symbol": "ALGO/EUR", "base_asset": "ALGO", "side": "sell",
            "exchange_result": {
                "vol_exec": "254.25583355", "cost": "18.0", "fee": "0.15",
            },
        }
        def save(updated, revision):
            return revision + 1
        with (
            patch.dict("os.environ", {"TRADE_LIVE_ENABLED": "true"}),
            patch.object(live_worker, "load_or_create_live_state", return_value=(state, 1)),
            patch.object(live_worker, "_acquire_lease", side_effect=lambda s, r, n: (s, r + 1, "lease")),
            patch.object(live_worker, "fetch_eur_sek_rate", return_value={
                "rate": 11.0, "age_days": 0, "date": "2026-11-26",
            }),
            patch.object(live_worker, "run_read_only_preflight", return_value={
                "connected": True, "open_orders_clear": True,
            }),
            patch.object(live_worker, "get_account_balances", side_effect=[
                {"ZEUR": "0.1037", "ALGO": "254.25583355"},
                {"ZEUR": "19.0", "ALGO": "0"},
            ]),
            patch.object(live_worker, "scan_markets", return_value={"markets": [market]}),
            patch.object(live_worker, "build_news_radar", return_value={"headlines": [], "status": "no_fresh_matched_headlines", "headline_count": 0, "feeds": []}),
            patch.object(live_worker, "fetch_ohlc_candles", return_value={"candles": candles}),
            patch.object(live_worker, "_cross_signal", return_value=(False, True)),
            patch.object(live_worker, "_momentum_exit_signal", return_value=False),
            patch.object(live_worker, "rank_opportunities", return_value={"candidates": []}),
            patch.object(live_worker, "_select_watchlist", return_value=({"ALGO/EUR"}, 0)),
            patch.object(live_worker, "list_unapplied_order_intents", return_value=[]),
            patch.object(live_worker, "get_open_orders", return_value={}),
            patch.object(live_worker, "validate_limit_order", return_value={"validated": True}),
            patch.object(live_worker, "execute_journaled_limit_order", return_value={
                "status": "closed", "client_order_id": "f" * 32,
                "vol_exec": "254.25583355",
            }) as execute,
            patch.object(live_worker, "get_order_intent", return_value=intent),
            patch.object(live_worker, "mark_order_ledger_applied"),
            patch.object(live_worker, "save_live_state", side_effect=save),
        ):
            result = live_worker.run_live_tick()
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["status"], "running")
        execute.assert_not_called()
        self.assertIn("ALGO/EUR", state["positions"])
        self.assertEqual(state["cash_sek"], "1.14")
        self.assertEqual(result["budget_available_eur"], "0.1037")
        self.assertFalse(state["emergency_stop"])
        self.assertTrue(state["enabled"])
        self.assertNotIn("buy_blocked_reason", state)
        self.assertEqual(result["buying_enabled"], True)
        self.assertEqual(result["selling_enabled"], True)
        self.assertEqual(result["selling_enabled"], True)
        self.assertNotIn("daily_loss_review", result)

    def test_legacy_base_asset_fee_mismatch_is_reconciled_before_sell(self):
        state = dict(self.state)
        state["cash_sek"] = "1.16"
        state["peak_equity_sek"] = "215.52"
        state["day_start_equity_sek"] = "220.00"
        state["day_key"] = live_worker.datetime.now(live_worker.timezone.utc).date().isoformat()
        state["positions"] = {
            "ALGO/EUR": {
                "quantity": "254.25583355",
                "cost_basis_sek": "0.94",
                "base_asset": "ALGO",
            }
        }
        market = {
            "symbol": "ALGO/EUR", "api_pair": "ALGOEUR",
            "base_asset": "ALGO", "last": 0.074, "ask": 0.0741, "bid": 0.074,
            "spread_pct": 0.10, "volume_24h_quote_est": 25000.0,
            "min_order_qty": 1.0, "min_cost_quote": 1.0,
            "price_decimals": 5, "lot_decimals": 8,
        }
        candles = [{"timestamp": 1000 + i * 3600, "close": 0.074} for i in range(40)]
        actual = "252.22179157"
        intent = {
            "client_order_id": "f" * 32,
            "pair_symbol": "ALGO/EUR", "base_asset": "ALGO", "side": "sell",
            "exchange_result": {
                "vol_exec": actual, "cost": "18.0", "fee": "0.15",
            },
        }
        def save(updated, revision):
            return revision + 1
        submitted = {}
        def execute(**kwargs):
            submitted["quantity_before_order"] = state["positions"]["ALGO/EUR"]["quantity"]
            submitted["volume"] = kwargs["volume"]
            submitted["price"] = kwargs["price"]
            return {
                "status": "closed", "client_order_id": "f" * 32,
                "vol_exec": actual,
            }
        with (
            patch.dict("os.environ", {"TRADE_LIVE_ENABLED": "true"}),
            patch.object(live_worker, "load_or_create_live_state", return_value=(state, 1)),
            patch.object(live_worker, "_acquire_lease", side_effect=lambda s, r, n: (s, r + 1, "lease")),
            patch.object(live_worker, "fetch_eur_sek_rate", return_value={
                "rate": 11.0, "age_days": 0, "date": "2026-11-26",
            }),
            patch.object(live_worker, "run_read_only_preflight", return_value={
                "connected": True, "open_orders_clear": True,
            }),
            patch.object(live_worker, "get_account_balances", side_effect=[
                {"ZEUR": "0.1037", "ALGO": actual},
                {"ZEUR": "19.0", "ALGO": "0"},
            ]),
            patch.object(live_worker, "scan_markets", return_value={"markets": [market]}),
            patch.object(live_worker, "build_news_radar", return_value={"headlines": [], "status": "no_fresh_matched_headlines", "headline_count": 0, "feeds": []}),
            patch.object(live_worker, "fetch_ohlc_candles", return_value={"candles": candles}),
            patch.object(live_worker, "_cross_signal", return_value=(False, True)),
            patch.object(live_worker, "_momentum_exit_signal", return_value=True),
            patch.object(live_worker, "rank_opportunities", return_value={"candidates": []}),
            patch.object(live_worker, "_select_watchlist", return_value=({"ALGO/EUR"}, 0)),
            patch.object(live_worker, "list_unapplied_order_intents", return_value=[]),
            patch.object(live_worker, "get_open_orders", return_value={}),
            patch.object(live_worker, "validate_limit_order", return_value={"validated": True}),
            patch.object(live_worker, "execute_journaled_limit_order", side_effect=execute) as order,
            patch.object(live_worker, "get_order_intent", return_value=intent),
            patch.object(live_worker, "mark_order_ledger_applied"),
            patch.object(live_worker, "save_live_state", side_effect=save),
        ):
            result = live_worker.run_live_tick()
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["status"], "running")
        order.assert_called_once()
        self.assertEqual(submitted["quantity_before_order"], actual)
        self.assertEqual(submitted["volume"], Decimal(actual))
        # Sell IOC limit is deliberately marketable through the snapshot bid
        # by the configured 0.5% collar, not parked at a stale best bid.
        self.assertEqual(submitted["price"], Decimal("0.07363"))
        self.assertEqual(state["positions"], {})
        self.assertEqual(
            state["worker"]["last_balance_reconciliation"]["reason"],
            "legacy_0.8pct_base_asset_fee",
        )

    def test_transient_kraken_market_data_timeout_recovers_without_latching_stop(self):
        state = dict(self.state)
        state["enabled"] = False
        state["emergency_stop"] = True
        state["stop_reason"] = "Kraken market data unavailable: TimeoutError"

        def save(updated, revision):
            return revision + 1

        with (
            patch.dict("os.environ", {"TRADE_LIVE_ENABLED": "true"}),
            patch.object(live_worker, "load_or_create_live_state", return_value=(state, 7)),
            patch.object(live_worker, "_acquire_lease", side_effect=lambda s, r, n: (s, r + 1, "lease")),
            patch.object(live_worker, "fetch_eur_sek_rate", return_value={
                "rate": 11.0, "age_days": 0, "date": "2026-11-30",
            }),
            patch.object(live_worker, "run_read_only_preflight", return_value={
                "connected": True, "open_orders_clear": True,
            }),
            patch.object(live_worker, "get_account_balances", return_value={"ZEUR": "10"}),
            patch.object(live_worker, "list_unapplied_order_intents", return_value=[]),
            patch.object(
                live_worker, "scan_markets",
                side_effect=live_worker.KrakenPublicAPIError(
                    "Kraken market data unavailable: TimeoutError"
                ),
            ),
            patch.object(live_worker, "save_live_state", side_effect=save),
        ):
            result = live_worker.run_live_tick()

        self.assertEqual(result["status"], "retry_wait")
        self.assertTrue(state["enabled"])
        self.assertFalse(state["emergency_stop"])
        self.assertIsNone(state["stop_reason"])
        self.assertEqual(
            state["worker"]["last_blocker"],
            "transient_kraken_market_data_unavailable",
        )
        self.assertFalse(result["orders_enabled"])
        self.assertFalse(result["buying_enabled"])
        self.assertFalse(result["selling_enabled"])

    def test_disabled_live_state_runs_monitor_only_without_order_permissions(self):
        state = dict(self.state)
        state["enabled"] = False
        with (
            patch.object(live_worker, "load_or_create_live_state", return_value=(state, 2)),
            patch.object(live_worker, "fetch_eur_sek_rate", return_value={
                "rate": 11.0, "age_days": 0, "date": "2026-12-01",
            }),
            patch.object(live_worker, "run_read_only_preflight") as preflight,
            patch.object(live_worker, "scan_markets", return_value={
                "markets": [{"symbol": "LINK/EUR"}], "markets_found": 100,
            }) as markets,
            patch.object(live_worker, "rank_opportunities", return_value={
                "candidates": [{"symbol": "LINK/EUR"}],
            }),
            patch.object(live_worker, "build_news_radar", return_value={
                "status": "available", "headline_count": 0, "headlines": [],
            }),
            patch.object(live_worker, "execute_journaled_limit_order") as execute,
            patch.object(live_worker, "save_live_state", side_effect=lambda s, r: r + 1),
        ):
            result = live_worker.run_live_tick()
        self.assertEqual(result["status"], "monitor_only_paused")
        self.assertTrue(result["monitor_only"])
        self.assertEqual(result["markets_scanned"], 1)
        self.assertEqual(result["opportunities_found"], 1)
        self.assertFalse(state["enabled"])
        self.assertTrue(state["worker"]["monitor_only"])
        preflight.assert_not_called()
        markets.assert_called_once()
        execute.assert_not_called()


    def test_position_exit_diagnostic_explains_profit_and_hold_blockers(self):
        now = live_worker.datetime(2026, 12, 8, 12, 0, tzinfo=live_worker.timezone.utc)
        market = {
            "symbol": "ETH/EUR", "bid": "3000", "spread_pct": "0.10",
        }
        young_position = {
            "quantity": "0.01", "cost_basis_sek": "33000",
            "opened_at": (now - live_worker.timedelta(minutes=5)).isoformat(),
        }
        young = live_worker._position_exit_diagnostic(
            young_position, market, eur_sek=live_worker.Decimal("11"),
            fee_rate=live_worker.Decimal("0.004"), now=now,
            cross_down=False, momentum_exit=False,
            take_profit_exit=False, risk_exit=False,
        )
        self.assertEqual(young["decision"], "minimum_hold_period")
        self.assertGreaterEqual(young["age_minutes"], 0)

        mature_position = {
            "quantity": "0.01", "cost_basis_sek": "33000",
            "opened_at": (now - live_worker.timedelta(minutes=30)).isoformat(),
        }
        mature = live_worker._position_exit_diagnostic(
            mature_position, market, eur_sek=live_worker.Decimal("11"),
            fee_rate=live_worker.Decimal("0.004"), now=now,
            cross_down=False, momentum_exit=False,
            take_profit_exit=False, risk_exit=False,
        )
        self.assertEqual(mature["decision"], "net_profit_target_not_reached")
        self.assertIn("conservative_net_pnl_sek", mature)
        self.assertIn("required_net_profit_sek", mature)

    def test_confirmed_fill_is_journaled_before_state_is_marked_applied(self):
        from trading.live_worker import _recover_unapplied

        state = dict(self.state)
        state["cash_sek"] = "100.00"
        state["positions"] = {
            "ETH/EUR": {
                "quantity": "1",
                "cost_basis_sek": "100",
                "base_asset": "ETH",
                "opened_at": "2026-12-11T10:00:00+00:00",
            }
        }
        intent = {
            "client_order_id": "f" * 32,
            "pair_symbol": "ETH/EUR",
            "base_asset": "ETH",
            "side": "sell",
            "status": "closed",
            "updated_at": "2026-12-11T11:00:00+00:00",
            "exchange_result": {
                "vol_exec": "1",
                "cost": "10",
                "fee": "0.04",
            },
        }
        order = []
        with (
            patch.object(live_worker, "list_unapplied_order_intents", return_value=[intent]),
            patch.object(live_worker, "record_trade_event", side_effect=lambda event: order.append(("journal", event))),
            patch.object(live_worker, "save_live_state", side_effect=lambda _state, revision: order.append(("save", revision)) or revision + 1),
            patch.object(live_worker, "mark_order_ledger_applied", side_effect=lambda _client_id: order.append(("ack", None))),
        ):
            updated, revision, recovered = _recover_unapplied(
                state, 7, Decimal("11")
            )

        self.assertTrue(recovered)
        self.assertEqual(revision, 8)
        self.assertEqual([item[0] for item in order], ["journal", "save", "ack"])
        self.assertEqual(order[0][1]["client_order_id"], "f" * 32)
        self.assertEqual(updated["trades"][-1]["side"], "sell")

    def test_direct_confirmed_fill_uses_the_same_durable_journal_path(self):
        state = dict(self.state)
        state["cash_sek"] = "100.00"
        state["positions"] = {
            "ETH/EUR": {
                "quantity": "1",
                "cost_basis_sek": "100",
                "base_asset": "ETH",
                "opened_at": "2026-12-11T10:00:00+00:00",
            }
        }
        intent = {
            "client_order_id": "g" * 32,
            "pair_symbol": "ETH/EUR",
            "base_asset": "ETH",
            "side": "sell",
            "updated_at": "2026-12-11T11:00:00+00:00",
            "exchange_result": {
                "vol_exec": "1", "cost": "10", "fee": "0.04",
            },
        }
        with patch.object(live_worker, "record_trade_event") as journal:
            updated = live_worker._apply_and_journal_intent_fill(
                state, intent, Decimal("11")
            )
        journal.assert_called_once()
        self.assertEqual(journal.call_args.args[0]["client_order_id"], "g" * 32)
        self.assertEqual(updated["trades"][-1]["side"], "sell")

    def test_shadow_research_runs_hourly_and_is_explicitly_paper_only(self):
        now = datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc)
        worker = {}
        checks = [
            {"symbol": "XBT/EUR", "blockers": ["rsi", "momentum"], "momentum_metrics": {"momentum_12_pct": 2.0}},
            {"symbol": "ETH/EUR", "blockers": ["momentum"], "momentum_metrics": {"momentum_12_pct": 1.4}},
        ]
        candles = {
            "XBT/EUR": [{"timestamp": 1, "close": 100.0}] * 50,
            "ETH/EUR": [{"timestamp": 1, "close": 100.0}] * 50,
        }
        research_result = {
            "mode": "paper_shadow_research_only",
            "execution_enabled": False,
            "orders_enabled": False,
            "withdrawals_enabled": False,
            "variants": {},
        }
        with patch.object(
            live_worker, "run_momentum_shadow_research",
            return_value=research_result,
        ) as run_research:
            result = live_worker._maybe_run_momentum_shadow_research(
                worker, checks, candles, {"ETH/EUR": 0.3, "XBT/EUR": 0.2},
                {"fee_rate": 0.01, "slippage_rate": 0.0015}, now,
            )
            self.assertFalse(result["execution_enabled"])
            self.assertFalse(result["orders_enabled"])
            self.assertEqual(result["pairs"][0]["symbol"], "ETH/EUR")
            self.assertEqual(run_research.call_count, 4)
            self.assertEqual(
                [call.kwargs["fee_rate"] for call in run_research.call_args_list],
                [0.01, 0.008, 0.01, 0.008],
            )
            # A second tick inside the one-hour interval reuses the saved report.
            again = live_worker._maybe_run_momentum_shadow_research(
                worker, checks, candles, {"ETH/EUR": 0.3, "XBT/EUR": 0.2},
                {"fee_rate": 0.01, "slippage_rate": 0.0015},
                now + timedelta(minutes=10),
            )
            self.assertEqual(again, result)
            self.assertEqual(run_research.call_count, 4)

    def test_live_watchlist_keeps_fast_lane_and_scans_oldest_markets_first(self):
        candidates = [
            {"symbol": f"COIN{i}/EUR"} for i in range(8)
        ] + [{"symbol": "HELD/EUR"}]
        last_scan_at = {
            "COIN0/EUR": "2026-11-30T05:00:00+00:00",
            "COIN1/EUR": "2026-11-30T05:01:00+00:00",
            "COIN2/EUR": "2026-11-30T05:02:00+00:00",
            "COIN3/EUR": "2026-11-30T05:03:00+00:00",
            "COIN4/EUR": "2026-11-30T05:04:00+00:00",
            "COIN5/EUR": "2026-11-30T05:05:00+00:00",
            "COIN6/EUR": "2026-11-30T05:06:00+00:00",
            "COIN7/EUR": "2026-11-30T05:07:00+00:00",
        }
        selected, _ = live_worker._select_watchlist(
            candidates, {"HELD/EUR": {}}, 0,
            last_scan_at=last_scan_at, limit=4, priority_count=1,
        )
        self.assertIn("COIN0/EUR", selected)  # Highest-ranked fast-lane candidate.
        self.assertIn("COIN1/EUR", selected)  # Oldest remaining scan is selected for coverage.
        self.assertIn("HELD/EUR", selected)   # Open holdings are never starved.
        self.assertEqual(len(selected), 4)

    def test_live_watchlist_prioritizes_never_scanned_markets(self):
        candidates = [{"symbol": f"COIN{i}/EUR"} for i in range(6)]
        selected, _ = live_worker._select_watchlist(
            candidates, {}, 0,
            last_scan_at={"COIN0/EUR": "2026-11-30T05:00:00+00:00"},
            limit=3, priority_count=1,
        )
        self.assertIn("COIN0/EUR", selected)
        self.assertIn("COIN1/EUR", selected)
        self.assertIn("COIN2/EUR", selected)


if __name__ == "__main__":
    unittest.main()
