import asyncio
import os
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException

from nexora_admin import _require_admin, nexora_admin_ui


class NexoraAdminAuthTests(unittest.TestCase):
    def test_missing_server_token_fails_closed(self):
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(HTTPException) as raised:
                _require_admin("anything")
        self.assertEqual(raised.exception.status_code, 503)

    def test_missing_or_wrong_client_token_is_rejected(self):
        with patch.dict(os.environ, {"NEXORA_ADMIN_TOKEN": "private-secret"}):
            for supplied in (None, "", "wrong-secret"):
                with self.subTest(supplied=supplied):
                    with self.assertRaises(HTTPException) as raised:
                        _require_admin(supplied)
                    self.assertEqual(raised.exception.status_code, 401)

    def test_correct_token_is_accepted(self):
        with patch.dict(os.environ, {"NEXORA_ADMIN_TOKEN": "private-secret"}):
            self.assertIsNone(_require_admin("private-secret"))

    def test_admin_ui_route_serves_existing_html(self):
        response = asyncio.run(nexora_admin_ui())
        self.assertTrue(Path(response.path).is_file())
        html = Path(response.path).read_text(encoding="utf-8")
        self.assertIn("Produktstudio", html)
        self.assertIn("/api/cj/products", html)
        self.assertIn("/api/nexora/admin/costing/calculate", html)
        self.assertIn('verified_only:"true"', html)
        self.assertIn('id="zip" value="69292"', html)
        self.assertIn("lagerdata saknas", html)
        self.assertIn("inget verifierat lager", html)
        self.assertIn('id="usdSekRate"', html)
        self.assertIn('id="shippingOption"', html)
        self.assertIn('id="applyQuote"', html)
        self.assertIn("latestShippingOptions", html)
        self.assertIn("total_postage_fee_usd", html)
        self.assertIn("Frakten är fortfarande preliminär", html)
        self.assertIn('id="autoCandidate"', html)
        self.assertIn("DAD7E482-1AE7-4608-A083-00713BF492E8", html)
        self.assertIn("api.frankfurter.app/latest?from=USD&to=SEK", html)
        self.assertIn("Automatisk preliminär kontroll klar", html)


if __name__ == "__main__":
    unittest.main()
