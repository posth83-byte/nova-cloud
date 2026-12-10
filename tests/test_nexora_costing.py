import unittest
from decimal import Decimal

from nexora_costing import calculate_unit_economics


class NexoraCostingTests(unittest.TestCase):
    def test_includes_vat_and_fee_effects_in_profit(self):
        result = calculate_unit_economics(
            sale_price_incl_vat_sek=500,
            supplier_product_cost_sek=180,
            supplier_shipping_sek=45,
            customs_and_import_fees_sek=10,
            sales_vat_rate="0.25",
            payment_fee_rate="0.029",
            payment_fixed_fee_sek=2,
            returns_reserve_rate="0.02",
            marketing_cost_per_order_sek=15,
        )
        self.assertEqual(result["sales_vat_component_sek"], Decimal("100.00"))
        self.assertEqual(result["revenue_excl_vat_sek"], Decimal("400.00"))
        self.assertEqual(result["payment_fee_sek"], Decimal("14.50"))
        self.assertEqual(result["returns_reserve_sek"], Decimal("10.00"))
        self.assertEqual(result["estimated_profit_per_order_sek"], Decimal("123.50"))
        self.assertTrue(result["profitable_at_current_price"])

    def test_break_even_price_produces_zero_profit(self):
        result = calculate_unit_economics(
            sale_price_incl_vat_sek=0,
            supplier_product_cost_sek=100,
            supplier_shipping_sek=20,
            sales_vat_rate="0.25",
        )
        self.assertEqual(result["break_even_sale_price_incl_vat_sek"], Decimal("150.00"))
        self.assertEqual(result["target_sale_price_incl_vat_sek"], Decimal("150.00"))
        self.assertFalse(result["profitable_at_current_price"])

    def test_target_price_adds_requested_profit(self):
        result = calculate_unit_economics(
            sale_price_incl_vat_sek=300,
            supplier_product_cost_sek=100,
            supplier_shipping_sek=20,
            sales_vat_rate="0.25",
            target_profit_per_order_sek=50,
        )
        self.assertEqual(result["target_sale_price_incl_vat_sek"], Decimal("212.50"))

    def test_zero_vat_is_supported_when_category_requires_it(self):
        result = calculate_unit_economics(
            sale_price_incl_vat_sek=150,
            supplier_product_cost_sek=100,
            supplier_shipping_sek=20,
            sales_vat_rate=0,
        )
        self.assertEqual(result["sales_vat_component_sek"], Decimal("0.00"))
        self.assertEqual(result["estimated_profit_per_order_sek"], Decimal("30.00"))

    def test_rejects_negative_cost(self):
        with self.assertRaisesRegex(ValueError, "non-negative"):
            calculate_unit_economics(
                sale_price_incl_vat_sek=200,
                supplier_product_cost_sek=-1,
                supplier_shipping_sek=10,
                sales_vat_rate="0.25",
            )

    def test_rejects_invalid_vat_rate(self):
        with self.assertRaisesRegex(ValueError, "sales_vat_rate"):
            calculate_unit_economics(
                sale_price_incl_vat_sek=200,
                supplier_product_cost_sek=50,
                supplier_shipping_sek=10,
                sales_vat_rate=1,
            )

    def test_rejects_fees_that_consume_all_revenue(self):
        with self.assertRaisesRegex(ValueError, "no positive contribution"):
            calculate_unit_economics(
                sale_price_incl_vat_sek=200,
                supplier_product_cost_sek=50,
                supplier_shipping_sek=10,
                sales_vat_rate="0.25",
                payment_fee_rate="0.8",
                returns_reserve_rate="0.1",
            )

    def test_fixed_fees_and_marketing_are_included(self):
        result = calculate_unit_economics(
            sale_price_incl_vat_sek=300,
            supplier_product_cost_sek=100,
            supplier_shipping_sek=20,
            sales_vat_rate="0.25",
            payment_fixed_fee_sek=3,
            marketing_cost_per_order_sek=12,
        )
        self.assertEqual(result["estimated_profit_per_order_sek"], Decimal("105.00"))


if __name__ == "__main__":
    unittest.main()
