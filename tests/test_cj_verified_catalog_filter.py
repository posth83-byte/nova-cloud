import asyncio
import unittest
from unittest.mock import patch

import cj_dropshipping as cj


class CJVerifiedCatalogFilterTests(unittest.TestCase):
    def _run_search(self, verified_only):
        fake_response = {
            "code": 200,
            "data": {
                "content": [{
                    "productList": [{
                        "id": "product-verified-1",
                        "nameEn": "Wireless charger",
                        "nowPrice": "3.20",
                    }]
                }],
                "totalRecords": 1,
            },
        }
        with patch.object(cj, "_cj_get", return_value=fake_response) as mock_get:
            result = asyncio.run(cj.cj_search_products(
                keyword="wireless charger",
                page=1,
                size=20,
                warehouse_country_code="",
                verified_only=verified_only,
            ))
        return result, mock_get

    def test_default_verified_search_sends_cj_verified_warehouse_filter(self):
        result, mock_get = self._run_search(verified_only=True)

        mock_get.assert_called_once()
        path, params = mock_get.call_args.args
        self.assertEqual(path, "/product/listV2")
        self.assertEqual(params["verifiedWarehouse"], 1)
        self.assertTrue(result["verified_only"])
        self.assertEqual(result["verified_warehouse_filter"], 1)
        self.assertEqual(result["products"][0]["supplier_product_id"], "product-verified-1")

    def test_diagnostic_search_can_explicitly_disable_verified_filter(self):
        result, mock_get = self._run_search(verified_only=False)

        mock_get.assert_called_once()
        params = mock_get.call_args.args[1]
        self.assertNotIn("verifiedWarehouse", params)
        self.assertFalse(result["verified_only"])
        self.assertIsNone(result["verified_warehouse_filter"])

    def test_product_detail_does_not_claim_stock_checked_when_inventory_is_missing(self):
        product = cj._product_detail_row({
            "id": "product-1",
            "stanProducts": [{"id": "variant-1", "sku": "SKU-1"}],
        })
        self.assertFalse(product["variants"][0]["stock_checked"])
        self.assertEqual(product["variants"][0]["inventory"], [])

    def test_product_detail_marks_explicit_empty_inventory_as_checked(self):
        product = cj._product_detail_row({
            "id": "product-1",
            "stanProducts": [{"id": "variant-1", "sku": "SKU-1", "invs": []}],
        })
        self.assertTrue(product["variants"][0]["stock_checked"])


if __name__ == "__main__":
    unittest.main()
