import unittest
import cj_dropshipping as cj
from unittest.mock import patch

from cj_dropshipping import _product_rows, _product_detail_row, _available_variant_origins, _shipping_quote_rows, _TOKEN_STATE, _CATALOG_CACHE, _token, _cj_get, _cj_post, _request, _is_auth_error


class CJDropshippingCatalogTests(unittest.TestCase):
    def setUp(self):
        _TOKEN_STATE.update({"access_token": "", "refresh_token": "", "expires_at": 0.0})
        _CATALOG_CACHE.clear()
        cj._CJ_RATE_LIMIT_UNTIL = 0.0

    def test_product_mapping_uses_documented_nested_listv2_response(self):
        products = _product_rows({
            "content": [{
                "productList": [{
                    "id": "pid-123",
                    "nameEn": "Desk lamp",
                    "bigImage": "https://example.com/lamp.jpg",
                    "nowPrice": "8.40",
                    "sellPrice": "12.00",
                }],
                "relatedCategoryList": [],
                "keyWord": "desk lamp",
            }]
        })
        self.assertEqual(len(products), 1)
        self.assertEqual(products[0]["supplier_product_id"], "pid-123")
        self.assertEqual(products[0]["supplier_product_id_type"], "product_id_not_variant_id")
        self.assertEqual(products[0]["supplier_price_usd"], "8.40")
        self.assertFalse(products[0]["variant_details_loaded"])
        self.assertFalse(products[0]["stock_checked"])
        self.assertIsNone(products[0]["retail_price"])

    def test_product_mapping_keeps_flat_response_fallback(self):
        products = _product_rows({
            "content": [{
                "id": "pid-flat",
                "nameEn": "Desk lamp",
                "bigImage": "https://example.com/lamp.jpg",
                "nowPrice": "8.40-12.00",
            }]
        })
        self.assertEqual(len(products), 1)
        self.assertEqual(products[0]["supplier_product_id"], "pid-flat")
        self.assertEqual(products[0]["supplier_price_usd"], "8.40-12.00")

    def test_invalid_product_groups_and_rows_are_ignored(self):
        self.assertEqual(_product_rows({"content": [None, {}, "bad"]}), [])
        self.assertEqual(_product_rows({"content": [{"productList": [None, {}, "bad"]}]}), [])

    def test_variant_origins_only_include_verified_positive_stock(self):
        origins = _available_variant_origins({
            "inventories": [
                {"countryCode": "CN", "totalInventory": 15, "verifiedWarehouse": 1},
                {"countryCode": "US", "totalInventory": 0, "verifiedWarehouse": 1},
                {"countryCode": "DE", "totalInventory": 40, "verifiedWarehouse": 2},
                {"countryCode": "SE", "totalInventory": "3", "verifiedWarehouse": "1"},
                None,
            ]
        })
        self.assertEqual(origins, [
            {"country_code": "CN", "verified_stock": 15},
            {"country_code": "SE", "verified_stock": 3},
        ])

    def test_shipping_quote_mapping_keeps_usd_and_delivery_estimate(self):
        options = _shipping_quote_rows([
            {"logisticName": "Tracked Line", "logisticAging": "8-15", "logisticPrice": 4.25, "taxesFee": 0.4, "clearanceOperationFee": 0.1, "totalPostageFee": 4.75},
            None,
            "invalid",
        ])
        self.assertEqual(len(options), 1)
        self.assertEqual(options[0]["shipping_method"], "Tracked Line")
        self.assertEqual(options[0]["shipping_cost_usd"], 4.25)
        self.assertEqual(options[0]["total_postage_fee_usd"], 4.75)

    def test_product_detail_maps_variants_and_inventory_by_variant_id(self):
        product = _product_detail_row({
            "id": "pid-123",
            "nameen": "Desk lamp",
            "bigimg": "https://example.com/lamp.jpg",
            "saleStatus": "3",
            "isOnePsale": True,
            "propertyen": "Ordinary",
            "stanProducts": [
                {"id": "vid-1", "sku": "LAMP-BLK", "nameen": "Black", "variantkey": "Black", "sellprice": "8.40", "weight": 250, "img": "https://example.com/black.jpg"},
                {"id": "vid-2", "sku": "LAMP-WHT", "nameen": "White", "variantkey": "White", "sellprice": "8.90", "weight": 260},
            ],
            "variantInventory": [
                {"vid": "vid-1", "inventory": [{"countryCode": "CN", "totalInventory": 12, "cjInventory": 10}]},
            ],
        })
        self.assertEqual(product["product_id"], "pid-123")
        self.assertEqual(product["variant_count"], 2)
        self.assertEqual(product["variants"][0]["variant_id"], "vid-1")
        self.assertEqual(product["variants"][0]["inventory"][0]["totalInventory"], 12)
        self.assertTrue(product["variants"][0]["stock_checked"])
        self.assertFalse(product["variants"][1]["stock_checked"])
        self.assertFalse(product["shipping_checked"])
        self.assertIsNone(product["retail_price"])

    def test_product_detail_maps_documented_product_gallery_images(self):
        product = _product_detail_row({
            "id": "pid-gallery",
            "nameen": "Desk lamp",
            "bigimg": "https://cdn.example.com/main.jpg",
            "newImgList": [
                "https://cdn.example.com/main.jpg",
                "https://cdn.example.com/detail-1.jpg",
                "https://cdn.example.com/detail-2.jpg",
                "javascript:alert(1)",
            ],
            "filmImages": ["https://cdn.example.com/real-shot.jpg"],
            "stanProducts": [
                {
                    "id": "vid-1",
                    "sku": "LAMP-BLK",
                    "img": "https://cdn.example.com/variant-black.jpg",
                }
            ],
        })
        self.assertEqual(
            [image["src"] for image in product["gallery"]],
            [
                "https://cdn.example.com/main.jpg",
                "https://cdn.example.com/detail-1.jpg",
                "https://cdn.example.com/detail-2.jpg",
                "https://cdn.example.com/real-shot.jpg",
            ],
        )
        self.assertTrue(all(image["alt"] == "Desk lamp" for image in product["gallery"]))
        self.assertEqual(product["variants"][0]["image"], "https://cdn.example.com/variant-black.jpg")
        self.assertEqual(product["image"], "https://cdn.example.com/main.jpg")

    def test_http_401_is_recognized_as_expired_access_token(self):
        self.assertTrue(_is_auth_error(RuntimeError("CJ API HTTP 401: Unauthorized")))
        self.assertTrue(_is_auth_error(RuntimeError("CJ API error 1600001: token expired")))
        self.assertFalse(_is_auth_error(RuntimeError("CJ API HTTP 429: rate limited")))

    @patch("cj_dropshipping._request")
    @patch("cj_dropshipping._token", side_effect=["expired-token", "fresh-token"])
    def test_product_detail_retries_once_after_unauthorized_token(self, mock_token, mock_request):
        mock_request.side_effect = [
            RuntimeError("CJ API HTTP 401: Unauthorized"),
            {"code": 200, "data": {"id": "pid-1"}},
        ]
        result = _cj_post("/product/productDetail/query", {"id": "pid-1"})
        self.assertEqual(result["data"]["id"], "pid-1")
        self.assertEqual(mock_request.call_count, 2)
        self.assertEqual(mock_token.call_count, 2)
        self.assertEqual(mock_request.call_args_list[0].kwargs["access_token"], "expired-token")
        self.assertEqual(mock_request.call_args_list[1].kwargs["access_token"], "fresh-token")

    @patch("cj_dropshipping._request")
    @patch("cj_dropshipping._token", return_value="test-token")
    def test_identical_product_detail_posts_use_cache(self, mock_token, mock_request):
        mock_request.return_value = {"code": 200, "data": {"id": "pid-1"}}
        first = _cj_post("/product/productDetail/query", {"id": "pid-1"})
        second = _cj_post("/product/productDetail/query", {"id": "pid-1"})
        self.assertEqual(first, second)
        mock_request.assert_called_once()
        mock_token.assert_called_once()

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

    def test_rate_limit_activates_fail_closed_cooldown(self):
        cj._activate_rate_limit_cooldown()
        self.assertGreater(cj._rate_limit_remaining(), 0)
        with self.assertRaisesRegex(RuntimeError, "rate-limit cooldown active"):
            cj._ensure_not_rate_limited()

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
