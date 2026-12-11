"""Regression tests for multi-horizon live entry confirmation."""
import unittest

from trading.worker import _momentum_entry_diagnostics, _momentum_entry_signal


def candles_from_returns(returns):
    closes = [100.0]
    for index, value in enumerate(returns):
        closes.append(closes[-1] * (1.0 + value / 100.0))
    return [
        {"timestamp": (index + 1) * 300, "close": close}
        for index, close in enumerate(closes)
    ]


class LiveEntrySignalTests(unittest.TestCase):
    def test_cost_aware_multi_horizon_uptrend_is_confirmed(self):
        pattern = [-0.30, 0.38, 0.38]
        candles = candles_from_returns(pattern * 13 + [-0.25, 0.32])
        self.assertTrue(_momentum_entry_signal(candles))

    def test_weak_positive_momentum_is_not_enough_to_cover_round_trip_costs(self):
        pattern = [-0.12, 0.15, -0.12, 0.15, -0.12, 0.15]
        candles = candles_from_returns(pattern * 14)
        self.assertFalse(_momentum_entry_signal(candles))

    def test_single_sharp_spike_is_not_chased(self):
        pattern = [-0.30, 0.38, 0.38]
        candles = candles_from_returns(pattern * 13 + [1.8, 1.8, 1.8])
        self.assertFalse(_momentum_entry_signal(candles))

    def test_sideways_chop_is_not_an_entry(self):
        candles = candles_from_returns([0.25, -0.25] * 40)
        self.assertFalse(_momentum_entry_signal(candles))

    def test_diagnostics_match_the_existing_entry_decision(self):
        patterns = [
            [-0.30, 0.38, 0.38] * 13 + [-0.25, 0.32],
            [-0.12, 0.15, -0.12, 0.15, -0.12, 0.15] * 14,
            [0.25, -0.25] * 20,
            [-0.30, 0.38, 0.38] * 13 + [1.8, 1.8, 1.8],
        ]
        for pattern in patterns:
            candles = candles_from_returns(pattern)
            diagnostics = _momentum_entry_diagnostics(candles)
            self.assertEqual(
                diagnostics["eligible"], _momentum_entry_signal(candles)
            )
            self.assertIsInstance(diagnostics["reasons"], list)
            self.assertIn("momentum_12_pct", diagnostics["metrics"])

    def test_diagnostics_name_missing_new_candle_and_short_history(self):
        candles = candles_from_returns([-0.30, 0.38, 0.38] * 14)
        stale = _momentum_entry_diagnostics(
            candles, after_timestamp=candles[-1]["timestamp"]
        )
        short = _momentum_entry_diagnostics(candles[:20])
        self.assertIn("no_new_closed_candle", stale["reasons"])
        self.assertIn("insufficient_closed_candles", short["reasons"])

    def test_weak_momentum_reports_specific_blockers(self):
        candles = candles_from_returns(
            [-0.12, 0.15, -0.12, 0.15, -0.12, 0.15] * 14
        )
        diagnostics = _momentum_entry_diagnostics(candles)
        self.assertFalse(diagnostics["eligible"])
        self.assertTrue(diagnostics["reasons"])
        self.assertTrue(any("momentum" in reason for reason in diagnostics["reasons"]))

    def test_only_new_closed_candles_can_trigger_entry(self):
        pattern = [-0.30, 0.38, 0.38]
        candles = candles_from_returns(pattern * 14)
        self.assertFalse(
            _momentum_entry_signal(candles, after_timestamp=candles[-1]["timestamp"])
        )


if __name__ == "__main__":
    unittest.main()
