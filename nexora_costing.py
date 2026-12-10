"""Transparent per-unit cost and margin calculator for Nordic Varda / NEXORA.

All monetary inputs are SEK. Supplier cost, freight and customs must be entered
excluding recoverable input VAT. VAT rate is explicit per product category;
this module never assumes a universal VAT rate or gives tax advice.
"""
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP


CENT = Decimal("0.01")


def _amount(value, name):
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a valid number.") from exc
    if not result.is_finite() or result < 0:
        raise ValueError(f"{name} must be a finite non-negative number.")
    return result


def _rate(value, name, *, allow_one=False):
    result = _amount(value, name)
    upper_ok = result <= Decimal("1") if allow_one else result < Decimal("1")
    if not upper_ok:
        raise ValueError(f"{name} must be between 0 and {'1' if allow_one else 'less than 1'}.")
    return result


def _money(value):
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def calculate_unit_economics(
    *,
    sale_price_incl_vat_sek,
    supplier_product_cost_sek,
    supplier_shipping_sek,
    customs_and_import_fees_sek=0,
    sales_vat_rate,
    payment_fee_rate=0,
    payment_fixed_fee_sek=0,
    returns_reserve_rate=0,
    marketing_cost_per_order_sek=0,
    target_profit_per_order_sek=0,
):
    """Calculate actual contribution, break-even price and target sale price.

    Percentages are decimal rates (e.g. 0.25 means 25%). Sale price includes
    consumer VAT. Payment fee and returns reserve are calculated on the
    customer-paid gross sale price. Income tax and fixed business overheads
    are not included.
    """
    gross = _amount(sale_price_incl_vat_sek, "sale_price_incl_vat_sek")
    product = _amount(supplier_product_cost_sek, "supplier_product_cost_sek")
    shipping = _amount(supplier_shipping_sek, "supplier_shipping_sek")
    customs = _amount(customs_and_import_fees_sek, "customs_and_import_fees_sek")
    fixed_fee = _amount(payment_fixed_fee_sek, "payment_fixed_fee_sek")
    marketing = _amount(marketing_cost_per_order_sek, "marketing_cost_per_order_sek")
    target_profit = _amount(target_profit_per_order_sek, "target_profit_per_order_sek")
    vat = _rate(sales_vat_rate, "sales_vat_rate")
    payment_rate = _rate(payment_fee_rate, "payment_fee_rate")
    reserve_rate = _rate(returns_reserve_rate, "returns_reserve_rate")

    net_factor = Decimal("1") / (Decimal("1") + vat)
    contribution_factor = net_factor - payment_rate - reserve_rate
    if contribution_factor <= 0:
        raise ValueError("VAT, payment fee and returns reserve leave no positive contribution per sale.")

    net_revenue = gross * net_factor
    vat_component = gross - net_revenue
    payment_fee = gross * payment_rate
    returns_reserve = gross * reserve_rate
    fixed_costs = product + shipping + customs + fixed_fee + marketing
    profit = gross * contribution_factor - fixed_costs
    break_even = fixed_costs / contribution_factor
    target_price = (fixed_costs + target_profit) / contribution_factor

    return {
        "currency": "SEK",
        "sale_price_incl_vat_sek": _money(gross),
        "sales_vat_rate": vat,
        "sales_vat_component_sek": _money(vat_component),
        "revenue_excl_vat_sek": _money(net_revenue),
        "supplier_product_cost_sek": _money(product),
        "supplier_shipping_sek": _money(shipping),
        "customs_and_import_fees_sek": _money(customs),
        "payment_fee_sek": _money(payment_fee),
        "payment_fixed_fee_sek": _money(fixed_fee),
        "returns_reserve_sek": _money(returns_reserve),
        "marketing_cost_per_order_sek": _money(marketing),
        "total_costs_excl_sales_vat_sek": _money(
            product + shipping + customs + payment_fee + fixed_fee + returns_reserve + marketing
        ),
        "estimated_profit_per_order_sek": _money(profit),
        "margin_on_revenue_excl_vat_pct": (
            _money((profit / net_revenue) * Decimal("100")) if net_revenue else None
        ),
        "break_even_sale_price_incl_vat_sek": _money(break_even),
        "target_sale_price_incl_vat_sek": _money(target_price),
        "target_profit_per_order_sek": _money(target_profit),
        "profitable_at_current_price": profit > 0,
        "notes": [
            "All amounts are SEK.",
            "Supplier product, shipping and customs inputs should exclude recoverable input VAT.",
            "Sales VAT rate must be selected for the actual product category.",
            "Income tax, refunds above the reserve, chargebacks and fixed overheads are not included.",
            "Freight and supplier charges must be confirmed before a product is listed.",
        ],
    }
