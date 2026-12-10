"""Protected NEXORA admin-only unit economics endpoint."""
import hmac
import os
from decimal import Decimal
from pathlib import Path

from fastapi import APIRouter, Header, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from nexora_costing import calculate_unit_economics


router = APIRouter(prefix="/api/nexora/admin", tags=["nexora-admin"])


class UnitEconomicsRequest(BaseModel):
    sale_price_incl_vat_sek: Decimal = Field(ge=0)
    supplier_product_cost_sek: Decimal = Field(ge=0)
    supplier_shipping_sek: Decimal = Field(ge=0)
    customs_and_import_fees_sek: Decimal = Field(default=Decimal("0"), ge=0)
    sales_vat_rate: Decimal = Field(ge=0, lt=1)
    payment_fee_rate: Decimal = Field(default=Decimal("0"), ge=0, lt=1)
    payment_fixed_fee_sek: Decimal = Field(default=Decimal("0"), ge=0)
    returns_reserve_rate: Decimal = Field(default=Decimal("0"), ge=0, lt=1)
    marketing_cost_per_order_sek: Decimal = Field(default=Decimal("0"), ge=0)
    target_profit_per_order_sek: Decimal = Field(default=Decimal("0"), ge=0)


@router.get("/ui", include_in_schema=False)
async def nexora_admin_ui():
    """Serve the private admin interface shell; data endpoints remain token-protected."""
    page = Path(__file__).resolve().parent / "nexora-admin" / "index.html"
    if not page.is_file():
        raise HTTPException(status_code=404, detail="NEXORA admin interface is not installed.")
    return FileResponse(page, media_type="text/html")


def _require_admin(supplied_token: str | None) -> None:
    expected = os.getenv("NEXORA_ADMIN_TOKEN", "").strip()
    supplied = (supplied_token or "").strip()
    if not expected:
        raise HTTPException(
            status_code=503,
            detail="NEXORA admin API is locked: configure NEXORA_ADMIN_TOKEN in Render.",
        )
    if not supplied or not hmac.compare_digest(
        supplied.encode("utf-8"), expected.encode("utf-8")
    ):
        raise HTTPException(status_code=401, detail="Invalid NEXORA admin token.")


@router.get("/status")
async def nexora_admin_status(x_nexora_admin_token: str | None = Header(default=None)):
    _require_admin(x_nexora_admin_token)
    return {
        "configured": True,
        "mode": "private_admin_only",
        "supplier_costs_public": False,
        "publishing_enabled": False,
        "checkout_enabled": False,
        "supplier_orders_enabled": False,
    }


@router.post("/costing/calculate")
async def nexora_admin_calculate(
    request: UnitEconomicsRequest,
    x_nexora_admin_token: str | None = Header(default=None),
):
    """Calculate private landed cost and margin; never writes or publishes data."""
    _require_admin(x_nexora_admin_token)
    try:
        return {
            "mode": "private_admin_only",
            "result": calculate_unit_economics(**request.model_dump()),
            "publishing_enabled": False,
            "supplier_orders_enabled": False,
        }
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
