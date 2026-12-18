"""NEXORA product database API.

Public reads are limited to active products. Admin writes can only create
inactive drafts; publishing and supplier ordering are intentionally absent.
"""
import hmac
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel, Field

router = APIRouter(prefix="/api/nexora", tags=["NEXORA store"])

PUBLIC_FIELDS = (
    "id,slug,name,description,category,price_sek,compare_at_price_sek,"
    "image_url,gallery_urls,featured,inventory_status"
)
ADMIN_FIELDS = PUBLIC_FIELDS + ",sku,supplier_name,supplier_product_url,active,created_at,updated_at"


class DraftProductCreate(BaseModel):
    slug: str = Field(min_length=2, max_length=120)
    name: str = Field(min_length=2, max_length=180)
    description: str = Field(default="", max_length=4000)
    category: str = Field(default="Övrigt", min_length=1, max_length=80)
    price_sek: int = Field(ge=0)
    compare_at_price_sek: int | None = Field(default=None, ge=0)
    image_url: str | None = Field(default=None, max_length=2000)
    gallery_urls: list[str] = Field(default_factory=list, max_length=12)
    sku: str | None = Field(default=None, max_length=120)
    supplier_name: str | None = Field(default=None, max_length=120)
    supplier_product_url: str | None = Field(default=None, max_length=2000)
    inventory_status: str = Field(default="supplier_stock")


def _credentials():
    base = os.getenv("SUPABASE_URL", "").strip().rstrip("/")
    key = (
        os.getenv("SUPABASE_SERVICE_ROLE_KEY", "").strip()
        or os.getenv("SUPABASE_SECRET_KEY", "").strip()
    )
    if not base or not key:
        raise HTTPException(status_code=503, detail="NEXORA database connection is not configured.")
    return base, key


def _supabase_request(method: str, table: str, query: str = "", payload=None, prefer: str = ""):
    base, key = _credentials()
    url = base + "/rest/v1/" + table
    if query:
        url += "?" + query
    body = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {
        "apikey": key,
        "Authorization": "Bearer " + key,
        "Accept": "application/json",
    }
    if body is not None:
        headers["Content-Type"] = "application/json"
    if prefer:
        headers["Prefer"] = prefer
    request = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=12) as response:
            raw = response.read().decode("utf-8")
            return json.loads(raw) if raw else []
    except urllib.error.HTTPError as error:
        # Never pass upstream response bodies, headers, or credentials to clients.
        raise HTTPException(status_code=502, detail="NEXORA database request failed.") from error
    except (urllib.error.URLError, TimeoutError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise HTTPException(status_code=503, detail="NEXORA database is temporarily unavailable.") from error


def _require_admin(supplied_token: str | None):
    expected = os.getenv("NEXORA_ADMIN_TOKEN", "").strip()
    supplied = (supplied_token or "").strip()
    if not expected:
        raise HTTPException(status_code=503, detail="NEXORA admin API is locked.")
    if not supplied or not hmac.compare_digest(supplied.encode(), expected.encode()):
        raise HTTPException(status_code=401, detail="Invalid NEXORA admin token.")


def _validate_https_url(value: str | None, field: str):
    if value is None or value == "":
        return
    parsed = urllib.parse.urlparse(value)
    if parsed.scheme != "https" or not parsed.netloc:
        raise HTTPException(status_code=422, detail=f"{field} must be a valid HTTPS URL.")


@router.get("/products")
async def list_public_products():
    """Return only explicitly active products; draft products remain private."""
    query = urllib.parse.urlencode({
        "select": PUBLIC_FIELDS,
        "active": "eq.true",
        "order": "featured.desc,created_at.desc",
        "limit": "100",
    })
    rows = _supabase_request("GET", "products", query=query)
    if not isinstance(rows, list):
        raise HTTPException(status_code=502, detail="Unexpected NEXORA product response.")
    return {"products": rows, "count": len(rows), "source": "supabase"}


@router.get("/admin/products")
async def list_admin_products(x_nexora_admin_token: str | None = Header(default=None)):
    _require_admin(x_nexora_admin_token)
    query = urllib.parse.urlencode({
        "select": ADMIN_FIELDS,
        "order": "updated_at.desc",
        "limit": "200",
    })
    rows = _supabase_request("GET", "products", query=query)
    if not isinstance(rows, list):
        raise HTTPException(status_code=502, detail="Unexpected NEXORA product response.")
    return {"products": rows, "count": len(rows), "publishing_enabled": False}


@router.post("/admin/products", status_code=201)
async def create_product_draft(
    draft: DraftProductCreate,
    x_nexora_admin_token: str | None = Header(default=None),
):
    """Persist a private draft. This endpoint can never publish or order stock."""
    _require_admin(x_nexora_admin_token)
    if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", draft.slug):
        raise HTTPException(status_code=422, detail="slug must contain lowercase letters, numbers and hyphens.")
    if draft.inventory_status not in {"in_stock", "supplier_stock", "preorder", "unavailable"}:
        raise HTTPException(status_code=422, detail="Invalid inventory status.")
    _validate_https_url(draft.image_url, "image_url")
    _validate_https_url(draft.supplier_product_url, "supplier_product_url")
    for image in draft.gallery_urls:
        _validate_https_url(image, "gallery_urls")
    payload = draft.model_dump()
    payload["active"] = False
    payload["featured"] = False
    query = urllib.parse.urlencode({"select": ADMIN_FIELDS})
    rows = _supabase_request(
        "POST", "products", query=query, payload=payload,
        prefer="return=representation",
    )
    if not isinstance(rows, list) or not rows:
        raise HTTPException(status_code=502, detail="NEXORA could not confirm the saved product draft.")
    return {"product": rows[0], "saved_as": "draft", "publishing_enabled": False}
