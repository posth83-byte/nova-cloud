"""Regression tests for resilient Kraken live-worker retry behavior."""
import unittest
from decimal import Decimal

from trading.live_worker import (
    _is_transient_private_error,
    _minimum_aware_buy_quantity,
    _open_order_matches_pair,
    _sell_spread_allowed,
)


class LiveWorkerResilienceTests(unittest.TestCase):
    def test_transient_private_api_failures_retry_but_auth_errors_do_not(self):
        self.assertTrue(_is_transient_private_error(
            "Kraken privat API svarade med HTTP 503."
        ))
        self.assertTrue(_is_transient_private_error(
            "Kraken privat API kunde inte verifieras (TimeoutError)."
        ))
        self.assertTrue(_is_transient_private_error(
            "Kraken API: EAPI:Rate limit exceeded"
        ))
        self.assertFalse(_is_transient_private_error(
            "Kraken API: EAPI:Invalid key"
        ))
        self.assertFalse(_is_transient_private_error(
            "Kraken API-nyckeln saknar nödvändiga behörigheter."
        ))

    def test_open_order_on_another_pair_does_not_block_this_pair(self):
        other_pair = {
            "order-1": {"descr": {"pair": "XETHZEUR"}}
        }
        same_pair = {
            "order-2": {"descr": {"pair": "XXBTZEUR"}}
        }
        unknown_pair = {"order-3": {"descr": {}}}
        self.assertFalse(_open_order_matches_pair(
            other_pair, "XXBTZEUR", "XBT/EUR"
        ))
        self.assertTrue(_open_order_matches_pair(
            same_pair, "XXBTZEUR", "XBT/EUR"
        ))
        # Unknown open-order metadata is treated as a local block, not a
        # portfolio-wide emergency stop.
        self.assertTrue(_open_order_matches_pair(
            unknown_pair, "XXBTZEUR", "XBT/EUR"
        ))

    def test_sell_spread_allows_bounded_exit_window_only(self):
        self.assertTrue(_sell_spread_allowed(Decimal("0.35")))
        self.assertTrue(_sell_spread_allowed(Decimal("0.90")))
        self.assertTrue(_sell_spread_allowed(Decimal("1.00")))
        self.assertFalse(_sell_spread_allowed(Decimal("1.01")))

    def test_buy_quantity_rounds_up_to_exchange_minimum_when_affordable(self):
        market = {"min_order_qty": "0", "min_cost_quote": "5"}
        quantity = _minimum_aware_buy_quantity(
            Decimal("0.0499999"), Decimal("100"), market,
            lot_decimals=6,
            spend_budget_sek=Decimal("510"),
            eur_sek=Decimal("10"),
            fee_rate=Decimal("0.004"),
            slippage_rate=Decimal("0.0015"),
        )
        self.assertEqual(quantity, Decimal("0.050000"))

    def test_buy_quantity_does_not_exceed_real_budget_to_force_minimum(self):
        market = {"min_order_qty": "0", "min_cost_quote": "5"}
        quantity = _minimum_aware_buy_quantity(
            Decimal("0.0499999"), Decimal("100"), market,
            lot_decimals=6,
            spend_budget_sek=Decimal("500"),
            eur_sek=Decimal("10"),
            fee_rate=Decimal("0.004"),
            slippage_rate=Decimal("0.0015"),
        )
        self.assertEqual(quantity, Decimal("0.049999"))


if __name__ == "__main__":
    unittest.main()
