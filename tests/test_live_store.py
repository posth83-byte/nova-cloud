"""Tests for the isolated persistent live order journal."""
import json
import unittest
from unittest.mock import patch

from trading import live_store


class FakeResponse:
    def __init__(self, value):
        self.value = value

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def read(self):
        return json.dumps(self.value).encode()


class LiveStoreTests(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict("os.environ", {
            "SUPABASE_URL": "https://example.supabase.co",
            "SUPABASE_SERVICE_ROLE_KEY": "not-a-real-key",
        })
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_initial_live_ledger_is_separate_and_disabled_by_default(self):
        state = live_store.create_initial_live_state()
        self.assertEqual(state["mode"], "live_spot")
        self.assertFalse(state["enabled"])
        self.assertFalse(state["emergency_stop"])
        self.assertEqual(state["cash_sek"], "200.00")
        self.assertNotIn("max_budget_sek", state["risk"])
        self.assertNotIn("paper_enabled", state)

    def test_live_state_initialization_persists_revision_one(self):
        with patch.object(live_store, "load_live_state", return_value=(None, 0)), \
             patch.object(live_store, "save_live_state", return_value=1) as save:
            state, revision = live_store.load_or_create_live_state()
        self.assertFalse(state["enabled"])
        self.assertEqual(revision, 1)
        save.assert_called_once_with(state, 0)

    def test_order_intent_is_persisted_before_submission_payload(self):
        captured = {}

        def fake_urlopen(request, timeout):
            captured["url"] = request.full_url
            captured["body"] = json.loads(request.data)
            captured["method"] = request.method
            return FakeResponse([captured["body"]])

        with patch.object(live_store.urllib.request, "urlopen", side_effect=fake_urlopen):
            row = live_store.create_order_intent(
                intent_id="12345678-1234-5678-1234-567812345678",
                client_order_id="a" * 32, pair="LINKEUR", side="buy",
                volume="1.25", limit_price="8.4",
                pair_symbol="LINK/EUR", base_asset="LINK",
            )
        self.assertEqual(captured["method"], "POST")
        self.assertIn("jarvis_live_order_intents", captured["url"])
        self.assertEqual(captured["body"]["status"], "prepared")
        self.assertEqual(captured["body"]["pair_symbol"], "LINK/EUR")
        self.assertEqual(captured["body"]["base_asset"], "LINK")
        self.assertEqual(row["client_order_id"], "a" * 32)

    def test_rejects_invalid_order_intent_before_database_call(self):
        with patch.object(live_store.urllib.request, "urlopen") as post:
            with self.assertRaises(live_store.LiveStoreError):
                live_store.create_order_intent(
                    intent_id="not-a-uuid", client_order_id="b" * 32,
                    pair="LINKEUR", side="buy", volume="1", limit_price="8",
                )
        post.assert_not_called()

    def test_revision_conflict_stops_live_state_overwrite(self):
        with patch.object(live_store, "_request", return_value=[]):
            with self.assertRaisesRegex(live_store.LiveStoreError, "revision"):
                live_store.save_live_state({"mode": "live"}, 4)

    def test_confirmed_trade_event_is_inserted_idempotently(self):
        captured = {}

        def fake_urlopen(request, timeout):
            captured["url"] = request.full_url
            captured["body"] = json.loads(request.data)
            captured["prefer"] = request.headers.get("Prefer")
            captured["method"] = request.method
            return FakeResponse([])

        event = {
            "timestamp": "2026-12-11T11:00:00+00:00",
            "client_order_id": "c" * 32,
            "pair": "ETH/EUR",
            "side": "sell",
            "quantity": "0.01",
            "cost_sek": "350.00",
            "fee_sek": "3.50",
            "realized_pnl_sek": "4.25",
            "realized_pnl_status": "known",
            "mode": "live_spot",
        }
        with patch.object(live_store.urllib.request, "urlopen", side_effect=fake_urlopen):
            live_store.record_trade_event(event)

        self.assertEqual(captured["method"], "POST")
        self.assertIn("jarvis_live_trade_events", captured["url"])
        self.assertIn("on_conflict=client_order_id", captured["url"])
        self.assertIn("ignore-duplicates", captured["prefer"])
        self.assertEqual(captured["body"]["client_order_id"], "c" * 32)
        self.assertEqual(captured["body"]["event"], event)

    def test_recent_trade_events_are_returned_newest_first_from_store(self):
        event = {"client_order_id": "d" * 32, "side": "buy"}
        with patch.object(live_store, "_request", return_value=[{"event": event}]) as request:
            rows = live_store.list_recent_trade_events(25)
        self.assertEqual(rows, [event])
        self.assertIn("jarvis_live_trade_events", request.call_args.args[0])
        self.assertIn("limit=25", request.call_args.args[2])

    def test_unknown_status_is_rejected(self):
        with patch.object(live_store, "_request") as request:
            with self.assertRaises(live_store.LiveStoreError):
                live_store.update_order_intent("a" * 32, status="retry")
        request.assert_not_called()


if __name__ == "__main__":
    unittest.main()
