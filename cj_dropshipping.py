"""Read-only CJ Dropshipping catalog integration for the Nordic Varda storefront.

This module deliberately does not create, pay for, or fulfill orders. Supplier
credentials remain server-side. The first rollout only enables catalog discovery.
"""
import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime

from fastapi import APIRouter, HTTPException, Query

router = APIRouter(prefix="/api/cj", tags=["CJ Dropshipping"])
CJ_API_BASE = "https://developers.cjdropshipping.com/api2.0/v1"
_TOKEN_LOCK = threading.Lock()
_TOKEN_STATE = {"access_token": "", "refresh_token": "", "expires_at": 0.0}
_CATALOG_CACHE = {}
_CATALOG_CACHE_LOCK = threading.Lock()
_CATALOG_CACHE_TTL_SECONDS = 900


def _request(method, path, payload=None, access_token=""):
    url = CJ_API_BASE + path
    body = None if payload is None else json.dumps(payload).encode("utf-8")
    headers = {"Accept": "application/json", "User-Agent": "NOVA-Nordic-Varda"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    if access_token:
        headers["CJ-Access-Token"] = access_token
    request = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            result = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as error:
        detail = error.read().decode("utf-8", errors="replace")[:400]
        raise RuntimeError(f"CJ API HTTP {error.code}: {detail}") from error
    except (urllib.error.URLError, TimeoutError) as error:
        raise RuntimeError("CJ API connection failed or timed out.") from error
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise RuntimeError("CJ API returned invalid JSON.") from error
    if not isinstance(result, dict):
        raise RuntimeError("CJ API returned an invalid response.")
    code = result.get("code")
    if code not in (None, 0, 200):
        raise RuntimeError(f"CJ API error {code}: {str(result.get('message') or 'Unknown error')[:240]}")
    return result


def _token(force_refresh=False):
    configured_access = os.getenv("CJ_ACCESS_TOKEN", "").strip()
    if configured_access and not force_refresh:
        return configured_access
    with _TOKEN_LOCK:
        now = time.time()
        if not force_refresh and _TOKEN_STATE["access_token"] and _TOKEN_STATE["expires_at"] > now + 300:
            return _TOKEN_STATE["access_token"]

        refresh = os.getenv("CJ_REFRESH_TOKEN", "").strip() or _TOKEN_STATE["refresh_token"]
        if refresh and force_refresh:
            result = _request("POST", "/authentication/refreshAccessToken", {"refreshToken": refresh})
        else:
            api_key = os.getenv("CJ_API_KEY", "").strip()
            if not api_key:
                raise RuntimeError("CJ API credentials are not configured in Render.")
            result = _request("POST", "/authentication/getAccessToken", {"apiKey": api_key})

        data = result.get("data") or {}
        access = str(data.get("accessToken") or "").strip()
        if not access:
            raise RuntimeError("CJ authentication did not return an access token.")
        expiry = data.get("accessTokenExpiryDate")
        try:
            expires_at = datetime.fromisoformat(str(expiry).replace("Z", "+00:00")).timestamp()
        except (TypeError, ValueError):
            expires_at = now + (170 * 24 * 60 * 60)
        _TOKEN_STATE.update({
            "access_token": access,
            "refresh_token": str(data.get("refreshToken") or refresh),
            "expires_at": expires_at,
        })
        return access


def _cj_get(path, params):
    # Catalog list calls consume CJ API points; reuse identical searches for 15 minutes.
    cache_key = (path, tuple(sorted((str(key), str(value)) for key, value in params.items())))
    now = time.time()
    with _CATALOG_CACHE_LOCK:
        cached = _CATALOG_CACHE.get(cache_key)
        if cached and cached[0] > now:
            return cached[1]
    token = _token()
    query = urllib.parse.urlencode(params)
    try:
        result = _request("GET", path + ("?" + query if query else ""), access_token=token)
    except RuntimeError as error:
        if "1600001" not in str(error):
            raise
        result = _request("GET", path + ("?" + query if query else ""), access_token=_token(force_refresh=True))
    with _CATALOG_CACHE_LOCK:
        _CATALOG_CACHE[cache_key] = (time.time() + _CATALOG_CACHE_TTL_SECONDS, result)
    return result


def _product_rows(data):
    """Map the documented listV2 envelope: content[].productList[]."""
    rows = []
    content = data.get("content", []) if isinstance(data, dict) else []
    for group in content if isinstance(content, list) else []:
        if not isinstance(group, dict):
            continue
        # CJ listV2 nests actual product records inside each content group's productList.
        # Keep a flat-row fallback for older fixtures or compatible API responses.
        products = group.get("productList")
        if not isinstance(products, list):
            products = [group] if group.get("id") else []
        for product in products:
            if not isinstance(product, dict) or not product.get("id"):
                continue
            rows.append({
                "supplier": "CJdropshipping",
                "supplier_product_id": str(product.get("id")),
                "supplier_product_id_type": "product_id_not_variant_id",
                "name": str(product.get("nameEn") or "Unnamed product")[:200],
                "image": str(product.get("bigImage") or ""),
                "supplier_price_usd": product.get("nowPrice") or product.get("sellPrice"),
                "source_currency": "USD",
                "variant_details_loaded": False,
                "stock_checked": False,
                "shipping_checked": False,
                "retail_price": None,
                "retail_price_note": "Not calculated: variant cost, shipping to Sweden, VAT, payment fees and target margin must be checked first.",
            })
    return rows


@router.get("/status")
async def cj_status():
    has_direct_token = bool(os.getenv("CJ_ACCESS_TOKEN", "").strip())
    has_api_key = bool(os.getenv("CJ_API_KEY", "").strip())
    has_refresh = bool(os.getenv("CJ_REFRESH_TOKEN", "").strip())
    return {
        "provider": "CJdropshipping",
        "configured": has_direct_token or has_api_key,
        "credentials_present": has_direct_token or has_api_key,
        "connection_verified": False,
        "authentication": "access_token" if has_direct_token else ("api_key" if has_api_key else "missing"),
        "refresh_token_configured": has_refresh,
        "catalog_mode": "read_only",
        "order_creation_enabled": False,
        "supplier_payment_enabled": False,
        "live_store_sync_enabled": False,
    }


@router.get("/products")
async def cj_search_products(
    keyword: str = Query(..., min_length=2, max_length=80),
    page: int = Query(1, ge=1, le=100),
    size: int = Query(20, ge=1, le=30),
    warehouse_country_code: str = Query("", pattern=r"^([A-Z]{2})?$"),
):
    """Search the CJ catalog. Read-only; no listing, checkout or supplier order."""
    try:
        params = {"keyWord": keyword.strip(), "page": page, "size": size, "features": "enable_category"}
        if warehouse_country_code:
            params["countryCode"] = warehouse_country_code
        result = _cj_get("/product/listV2", params)
        data = result.get("data") or {}
        products = _product_rows(data)
        return {
            "provider": "CJdropshipping",
            "mode": "read_only",
            "keyword": keyword.strip(),
            "page": page,
            "page_size": size,
            "warehouse_country_filter": warehouse_country_code or None,
            "total_records": data.get("totalRecords", 0) if isinstance(data, dict) else 0,
            "products": products,
            "note": "listV2 returns product IDs, not variant IDs. Variant pricing, stock and Sweden shipping must be checked separately before publication.",
        }
    except RuntimeError as error:
        message = str(error)
        if "credentials are not configured" in message:
            raise HTTPException(status_code=503, detail="CJ is not connected yet. Add CJ_API_KEY in Render Environment.") from error
        raise HTTPException(status_code=502, detail="CJ catalog request failed. Check CJ credentials and API status.") from error
