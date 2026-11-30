"""Tests for the live scheduler fallback cadence guard."""
import unittest
from datetime import datetime, timedelta, timezone

from trading.live_scheduler import is_live_tick_due


class LiveSchedulerTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 11, 30, 5, 15, tzinfo=timezone.utc)

    def test_missing_tick_is_due(self):
        self.assertTrue(is_live_tick_due(None, now=self.now))

    def test_recent_github_tick_suppresses_fallback_duplicate(self):
        last = (self.now - timedelta(minutes=3)).isoformat()
        self.assertFalse(is_live_tick_due(last, now=self.now))

    def test_tick_becomes_due_after_fallback_window(self):
        last = (self.now - timedelta(seconds=331)).isoformat()
        self.assertTrue(is_live_tick_due(last, now=self.now))

    def test_malformed_timestamp_fails_open_to_attempt_a_tick(self):
        self.assertTrue(is_live_tick_due("not-a-timestamp", now=self.now))

    def test_future_timestamp_does_not_trigger_duplicate(self):
        future = (self.now + timedelta(minutes=1)).isoformat()
        self.assertFalse(is_live_tick_due(future, now=self.now))

    def test_rejects_negative_interval(self):
        with self.assertRaises(ValueError):
            is_live_tick_due(None, now=self.now, min_interval_seconds=-1)


if __name__ == "__main__":
    unittest.main()
