import os
import unittest
from unittest.mock import patch

from fastapi import HTTPException

from nexora_admin import _require_admin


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


if __name__ == "__main__":
    unittest.main()
