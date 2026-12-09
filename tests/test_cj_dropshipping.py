import unittest
from unittest.mock import patch

from cj_dropshipping import _product_rows, _TOKEN_STATE, _token


class CJDropshippingCatalogTests(unittest.TestCase):
    def setUp(self):
        _TOKEN_STATE.update({"access_token": "", "refresh_token": "", "expires_at": 0.0})

    def test_product_mapping_keeps_supplier_cost_in_usd_and_no_retail_price(self):
        products = _product_rows({
            "content": [{"productList": [{
                "id": "cj-123", "nameEn": "Desk lamp", "sku": "LAMP-1",
                "bigImage": "https://example.com/lamp.jpg", "nowPrice": "8.40",
                "totalVerifiedInventory": 24, "threeCategoryName": "Lighting",
                "deliveryCycle": "3-5", "addMarkStatus": 1
            }]}]
        })
        self.assertEqual(len(products), 1)
        self.assertEqual(products[0]["supplier_price_usd"], "8.40")
        self.assertEqual(products[0]["source_currency"], "USD")
        self.assertIsNone(products[0]["retail_price"])
        self.assertEqual(products[0]["stock"], 24)

    def test_invalid_product_rows_are_ignored(self):
        self.assertEqual(_product_rows({"content": [{"productList": [None, {}, "bad"]}]}), [])

    @patch.dict("os.environ", {"CJ_API_KEY": "", "CJ_ACCESS_TOKEN": "", "CJ_REFRESH_TOKEN": ""}, clear=False)
    def test_missing_credentials_fail_closed(self):
        with self.assertRaisesRegex(RuntimeError, "credentials are not configured"):
            _token()


if __name__ == "__main__":
    unittest.main()
