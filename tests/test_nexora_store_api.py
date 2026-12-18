import asyncio
import unittest
from unittest.mock import patch

from fastapi import HTTPException

import nexora_store_api as api


class NexoraStoreApiTests(unittest.TestCase):
    def test_public_products_query_only_returns_active_rows(self):
        captured = {}

        def fake_request(method, table, query="", payload=None, prefer=""):
            captured.update(method=method, table=table, query=query)
            return [{"id": "p1", "active": True}]

        with patch.object(api, "_supabase_request", side_effect=fake_request):
            result = asyncio.run(api.list_public_products())

        self.assertEqual(result["count"], 1)
        self.assertEqual(captured["method"], "GET")
        self.assertEqual(captured["table"], "products")
        self.assertIn("active=eq.true", captured["query"])
        self.assertNotIn("supplier_product_url", captured["query"])

    def test_admin_draft_requires_token(self):
        with patch.dict("os.environ", {"NEXORA_ADMIN_TOKEN": "expected-token"}):
            with self.assertRaises(HTTPException) as exc:
                api._require_admin("wrong-token")
        self.assertEqual(exc.exception.status_code, 401)

    def test_create_draft_always_forces_inactive(self):
        captured = {}

        def fake_request(method, table, query="", payload=None, prefer=""):
            captured.update(method=method, table=table, payload=payload, prefer=prefer)
            return [{"id": "p1", **payload}]

        draft = api.DraftProductCreate(
            slug="sample-item",
            name="Sample item",
            price_sek=199,
            image_url="https://example.com/image.jpg",
            supplier_product_url="https://supplier.example/item",
        )
        with patch.dict("os.environ", {"NEXORA_ADMIN_TOKEN": "expected-token"}):
            with patch.object(api, "_supabase_request", side_effect=fake_request):
                result = asyncio.run(api.create_product_draft(draft, "expected-token"))

        self.assertEqual(result["saved_as"], "draft")
        self.assertIs(captured["payload"]["active"], False)
        self.assertIs(captured["payload"]["featured"], False)
        self.assertEqual(captured["method"], "POST")

    def test_rejects_non_https_product_images(self):
        with self.assertRaises(HTTPException) as exc:
            api._validate_https_url("http://example.com/image.jpg", "image_url")
        self.assertEqual(exc.exception.status_code, 422)

    def test_rejects_invalid_slug_before_database_write(self):
        draft = api.DraftProductCreate(slug="Bad Slug", name="Sample", price_sek=10)
        with patch.dict("os.environ", {"NEXORA_ADMIN_TOKEN": "expected-token"}):
            with self.assertRaises(HTTPException) as exc:
                asyncio.run(api.create_product_draft(draft, "expected-token"))
        self.assertEqual(exc.exception.status_code, 422)


if __name__ == "__main__":
    unittest.main()
