import unittest

from trading.opportunity_radar import rank_opportunities


class OpportunityRadarTests(unittest.TestCase):
    def setUp(self):
        self.markets = [
            {
                "symbol": "XBT/EUR", "ask": 60000, "bid": 59940,
                "spread_pct": 0.1, "volume_24h_quote_est": 500000,
                "change_24h_pct": 4.2, "high_24h": 62000, "low_24h": 58000,
                "last": 60000, "min_order_qty": 0.0001, "min_cost_quote": 0.5,
            },
            {
                "symbol": "BAD/EUR", "ask": 1.01, "bid": 0.99,
                "spread_pct": 2.0, "volume_24h_quote_est": 100000,
                "change_24h_pct": 50, "high_24h": 2, "low_24h": 0.5,
                "last": 1, "min_order_qty": 1, "min_cost_quote": 0,
            },
        ]

    def test_ranks_candidate_but_never_creates_buy_signal(self):
        result = rank_opportunities(self.markets, equity_sek=200, eur_sek=11.2)
        self.assertEqual(result["eligible_count"], 1)
        candidate = result["candidates"][0]
        self.assertEqual(candidate["symbol"], "XBT/EUR")
        self.assertFalse(result["buy_signal"])
        self.assertFalse(candidate["buy_signal"])
        self.assertEqual(candidate["action"], "monitor_closely")
        self.assertTrue(candidate["buyable_with_current_budget"])
        self.assertIn("score_components", candidate)
        self.assertFalse(result["orders_enabled"])

    def test_keeps_good_market_visible_when_exchange_minimum_exceeds_budget(self):
        market = dict(self.markets[0])
        market["min_order_qty"] = 1
        result = rank_opportunities([market], equity_sek=1, eur_sek=11.2)
        self.assertEqual(result["eligible_count"], 1)
        candidate = result["candidates"][0]
        self.assertFalse(candidate["buyable_with_current_budget"])
        self.assertEqual(
            candidate["affordability_status"], "monitor_until_budget_covers_minimum"
        )
        self.assertEqual(candidate["action"], "monitor_for_reinvestment")
        self.assertIn("below_current_exchange_minimum", candidate["reasons"])
        self.assertFalse(candidate["buy_signal"])
        self.assertFalse(result["orders_enabled"])

    def test_rejects_invalid_input(self):
        with self.assertRaises(ValueError):
            rank_opportunities([], equity_sek=200, eur_sek=0)

    def test_rejects_negative_budget(self):
        with self.assertRaises(ValueError):
            rank_opportunities([], equity_sek=-1, eur_sek=11.2)


if __name__ == "__main__":
    unittest.main()
