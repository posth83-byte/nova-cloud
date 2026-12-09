import unittest
from unittest.mock import patch

from cj_dropshipping import _product_rows, _TOKEN_STATE, _CATALOG_CACHE, _token, _cj_get, _request


class CJDropshippingCatalogTests(unittest.TestCase):
    def setUp(self):
        _TOKEN_STATE.update({"access_token": "", "refresh_token": "", "expires_at": 0.0})
        _CATALOG_CACHE.clear()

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

    @patch("cj_dropshipping._request")
    @patch("cj_dropshipping._token", return_value="test-token")
    def test_identical_catalog_queries_use_cache(self, mock_token, mock_request):
        mock_request.return_value = {"code": 200, "data": {"content": []}}
        params = {"keyWord": "phone case", "page": 1, "size": 20}
        first = _cj_get("/product/listV2", params)
        second = _cj_get("/product/listV2", params)
        self.assertEqual(first, second)
        mock_request.assert_called_once()
        mock_token.assert_called_once()

    @patch("cj_dropshipping.urllib.request.urlopen", side_effect=TimeoutError("timeout"))
    def test_api_timeout_is_normalized(self, mock_urlopen):
        with self.assertRaisesRegex(RuntimeError, "connection failed or timed out"):
            _request("GET", "/product/listV2")
        mock_urlopen.assert_called_once()

    @patch.dict("os.environ", {"CJ_API_KEY": "", "CJ_ACCESS_TOKEN": "", "CJ_REFRESH_TOKEN": ""}, clear=False)
    def test_missing_credentials_fail_closed(self):
        with self.assertRaisesRegex(RuntimeError, "credentials are not configured"):
            _token()


if __name__ == "__main__":
    unittest.main()
