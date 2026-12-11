import math
import unittest

from trading.momentum_shadow import run_momentum_shadow_research


class MomentumShadowResearchTests(unittest.TestCase):
    def make_candles(self, count=360):
        rows = []
        close = 100.0
        pattern = [0.55, -0.8, 0.55, 0.55, 0.55, 0.55]
        for index in range(count):
            close *= 1.0 + pattern[index % len(pattern)] / 100.0
            rows.append({"timestamp": 1_700_000_000 + index * 300, "close": close})
        return rows

    def test_is_paper_only_and_reports_out_of_sample_horizons(self):
        result = run_momentum_shadow_research(self.make_candles())
        self.assertEqual(result["mode"], "paper_shadow_research_only")
        self.assertFalse(result["execution_enabled"])
        self.assertFalse(result["orders_enabled"])
        self.assertFalse(result["withdrawals_enabled"])
        self.assertEqual(result["sample"]["candles"], 360)
        self.assertEqual(
            result["sample"]["in_sample_candles"] + result["sample"]["out_of_sample_candles"],
            360,
        )
        self.assertEqual(
            set(result["variants"]["current"]["horizons"]),
            {"15m", "30m", "60m"},
        )

    def test_fee_and_slippage_reduce_net_return(self):
        candles = self.make_candles()
        with_costs = run_momentum_shadow_research(
            candles, spread_pct=0.2, fee_rate=0.01, slippage_rate=0.0015
        )
        without_costs = run_momentum_shadow_research(
            candles, spread_pct=0.0, fee_rate=0.0, slippage_rate=0.0
        )
        with_result = with_costs["variants"]["current"]["horizons"]["60m"]
        without_result = without_costs["variants"]["current"]["horizons"]["60m"]
        self.assertGreater(with_result["signals"], 0)
        self.assertGreater(without_result["signals"], 0)
        self.assertLess(
            with_result["average_net_return_pct"],
            without_result["average_net_return_pct"],
        )

    def test_shadow_variants_are_separate_and_current_thresholds_are_preserved(self):
        result = run_momentum_shadow_research(self.make_candles())
        variants = result["variants"]
        self.assertEqual(set(variants), {"current", "balanced_shadow", "relaxed_shadow"})
        self.assertEqual(variants["current"]["thresholds"]["hourly_min"], 2.5)
        self.assertEqual(variants["balanced_shadow"]["thresholds"]["hourly_min"], 1.5)
        self.assertEqual(variants["relaxed_shadow"]["thresholds"]["hourly_min"], 1.0)

    def test_rejects_bad_costs_and_short_history(self):
        with self.assertRaises(ValueError):
            run_momentum_shadow_research(self.make_candles(), fee_rate=0.2)
        with self.assertRaises(ValueError):
            run_momentum_shadow_research(self.make_candles(50))


if __name__ == "__main__":
    unittest.main()
