"""Tests for explicitly including held Kraken assets outside the top market list."""
import unittest
from unittest.mock import patch

from trading import kraken_monitor


class KrakenHeldAssetScanTests(unittest.TestCase):
    def test_include_assets_adds_held_markets_outside_top_volume_limit(self):
        pairs = {
            "XXBTZEUR": {
                "status": "online", "wsname": "XBT/EUR", "altname": "XBTEUR",
                "base": "XXBT", "quote": "ZEUR", "ordermin": "0.0001",
                "costmin": "0.5", "pair_decimals": 1, "lot_decimals": 8,
            },
            "ALGOEUR": {
                "status": "online", "wsname": "ALGO/EUR", "altname": "ALGOEUR",
                "base": "ALGO", "quote": "ZEUR", "ordermin": "1",
                "costmin": "1", "pair_decimals": 5, "lot_decimals": 8,
            },
        }
        def ticker(last, volume):
            return {
                "c": [str(last), "1"], "o": str(last), "v": ["0", str(volume)],
                "p": ["0", "1"], "a": [str(last + 0.001), "1"],
                "b": [str(last - 0.001), "1"], "h": ["0", str(last + 0.01)],
                "l": ["0", str(last - 0.01)],
            }
        tickers = {"XBTEUR": ticker(60000, 100000), "ALGOEUR": ticker(0.1, 100)}
        with patch.object(kraken_monitor, "_public_get", side_effect=[pairs, tickers]):
            result = kraken_monitor.scan_markets(
                quote="EUR", limit=1, include_assets=["ALGO"]
            )
        symbols = {row["symbol"] for row in result["markets"]}
        self.assertIn("XBT/EUR", symbols)
        self.assertIn("ALGO/EUR", symbols)
        self.assertEqual(result["mode"], "read_only")
        self.assertFalse(result["orders_enabled"])


if __name__ == "__main__":
    unittest.main()
