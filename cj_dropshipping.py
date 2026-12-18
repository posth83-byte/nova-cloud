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
# CJ's IP/account 429 limit can persist for a full day. Fail closed instead of
# repeatedly hitting the supplier and extending the lockout.
_CJ_RATE_LIMIT_COOLDOWN_SECONDS = 24 * 60 * 60
_CJ_RATE_LIMIT_LOCK = threading.Lock()
_CJ_RATE_LIMIT_UNTIL = 0.0


def _rate_limit_remaining():
    with _CJ_RATE_LIMIT_LOCK:
        return max(0, int(_CJ_RATE_LIMIT_UNTIL - time.time()))


def _activate_rate_limit_cooldown():
    global _CJ_RATE_LIMIT_UNTIL
    with _CJ_RATE_LIMIT_LOCK:
        _CJ_RATE_LIMIT_UNTIL = max(
            _CJ_RATE_LIMIT_UNTIL, time.time() + _CJ_RATE_LIMIT_COOLDOWN_SECONDS
        )


def _is_rate_limit_error(error):
    message = str(error).lower()
    return "http 429" in message or "error 429" in message or "1600200" in message or "too many requests" in message


def _ensure_not_rate_limited():
    remaining = _rate_limit_remaining()
    if remaining:
        raise RuntimeError(
            f"CJ rate-limit cooldown active; retry in approximately {remaining} seconds."
        )


def _request(method, path, payload=None, access_token=""):
    _ensure_not_rate_limited()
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
        if error.code == 429:
            _activate_rate_limit_cooldown()
        raise RuntimeError(f"CJ API HTTP {error.code}: {detail}") from error
    except (urllib.error.URLError, TimeoutError) as error:
        raise RuntimeError("CJ API connection failed or timed out.") from error
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise RuntimeError("CJ API returned invalid JSON.") from error
    if not isinstance(result, dict):
        raise RuntimeError("CJ API returned an invalid response.")
    code = result.get("code")
    if code not in (None, 0, 200):
        message = str(result.get("message") or "Unknown error")[:240]
        if str(code) == "429" or str(code) == "1600200" or "too many requests" in message.lower():
            _activate_rate_limit_cooldown()
        raise RuntimeError(f"CJ API error {code}: {message}")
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


def _safe_cj_error(error):
    """Expose a short CJ error code/message without returning credentials."""
    import re

    message = str(error)
    match = re.search(r"CJ API error (\d+)\s*:\s*(.*)", message, re.IGNORECASE)
    if match:
        code, detail = match.group(1), match.group(2)
    else:
        http_match = re.search(r"CJ API HTTP (\d+)", message, re.IGNORECASE)
        code = "HTTP_" + http_match.group(1) if http_match else "CONNECTION_ERROR"
        detail = message.split(":", 1)[-1].strip() if ":" in message else message
        try:
            parsed = json.loads(detail)
            if isinstance(parsed, dict):
                code = str(parsed.get("code") or code)
                detail = str(parsed.get("message") or parsed.get("msg") or "CJ rejected the request.")
        except (TypeError, ValueError):
            pass
    detail = re.sub(r"(?i)(accessToken|refreshToken|apiKey|CJ-Access-Token)[\s\"=:]+[^,\s\"}]+", r"\1=[REDACTED]", str(detail))
    detail = re.sub(r"(?i)Bearer\s+\S+", "Bearer [REDACTED]", detail)
    detail = re.sub(r"[^\w\s.,:;()/-]", "", detail)
    return {"code": str(code)[:40], "message": detail[:180] or "CJ request failed."}


def _is_auth_error(error):
    message = str(error)
    return (
        "CJ API error 401" in message
        or "CJ API error 1600001" in message
        or "CJ API HTTP 401" in message
    )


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
        if not _is_auth_error(error):
            raise
        result = _request("GET", path + ("?" + query if query else ""), access_token=_token(force_refresh=True))
    with _CATALOG_CACHE_LOCK:
        _CATALOG_CACHE[cache_key] = (time.time() + _CATALOG_CACHE_TTL_SECONDS, result)
    return result


def _cj_post(path, payload):
    """POST helper with the same token refresh and short cache policy as catalog GET."""
    cache_key = (path, tuple(sorted((str(key), str(value)) for key, value in payload.items())))
    now = time.time()
    with _CATALOG_CACHE_LOCK:
        cached = _CATALOG_CACHE.get(cache_key)
        if cached and cached[0] > now:
            return cached[1]
    token = _token()
    try:
        result = _request("POST", path, payload, access_token=token)
    except RuntimeError as error:
        if not _is_auth_error(error):
            raise
        result = _request("POST", path, payload, access_token=_token(force_refresh=True))
    with _CATALOG_CACHE_LOCK:
        _CATALOG_CACHE[cache_key] = (time.time() + _CATALOG_CACHE_TTL_SECONDS, result)
    return result


def _available_variant_origins(data):
    """Return only verified origins with positive stock from CJ variant inventory."""
    if not isinstance(data, dict):
        return []
    inventory = data.get("inventories")
    if not isinstance(inventory, list):
        inventory = data.get("inventory") if isinstance(data.get("inventory"), list) else []
    origins = []
    for row in inventory:
        if not isinstance(row, dict):
            continue
        country = str(row.get("countryCode") or "").upper()
        try:
            quantity = int(row.get("totalInventory") or row.get("totalInventoryNum") or 0)
            verified = int(row.get("verifiedWarehouse") or 0)
        except (TypeError, ValueError):
            continue
        if country and quantity > 0 and verified == 1:
            origins.append({"country_code": country, "verified_stock": quantity})
    return origins


def _shipping_quote_rows(data):
    """Normalize CJ's preliminary freightCalculate options without implying final cost."""
    rows = data if isinstance(data, list) else []
    options = []
    for item in rows:
        if not isinstance(item, dict):
            continue
        options.append({
            "shipping_method": str(item.get("logisticName") or ""),
            "delivery_estimate": str(item.get("logisticAging") or ""),
            "shipping_cost_usd": item.get("logisticPrice"),
            "taxes_fee_usd": item.get("taxesFee"),
            "customs_clearance_fee_usd": item.get("clearanceOperationFee"),
            "total_postage_fee_usd": item.get("totalPostageFee"),
        })
    return options


def _safe_image_urls(value):
    """Return unique HTTPS image URLs from CJ image fields only."""
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return []
        try:
            decoded = json.loads(raw) if raw.startswith("[") else None
        except (TypeError, ValueError):
            decoded = None
        values = decoded if isinstance(decoded, list) else [raw]
    elif isinstance(value, list):
        values = value
    else:
        return []

    urls = []
    for item in values:
        if not isinstance(item, str):
            continue
        url = item.strip()
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme != "https" or not parsed.netloc or parsed.username or parsed.password:
            continue
        if url not in urls:
            urls.append(url)
    return urls


def _product_detail_row(data):
    """Return a safe, compact product/variant view from CJ productDetail/query."""
    if not isinstance(data, dict):
        raise RuntimeError("CJ product detail returned an invalid data object.")
    inventory_by_vid = {}
    inventory_checked_vids = set()
    inventory_rows = data.get("variantInventory")
    for item in inventory_rows if isinstance(inventory_rows, list) else []:
        if isinstance(item, dict) and item.get("vid"):
            vid = str(item["vid"])
            inventory_by_vid[vid] = item.get("inventory", [])
            if isinstance(item.get("inventory"), list):
                inventory_checked_vids.add(vid)

    product_name = str(data.get("nameen") or data.get("nameEn") or "Unnamed product")[:200]
    main_images = _safe_image_urls(data.get("bigimg") or data.get("bigImage"))
    product_images = _safe_image_urls(data.get("newImgList"))
    if not product_images:
        product_images = _safe_image_urls(data.get("img"))
    real_shot_images = _safe_image_urls(data.get("filmImages"))
    gallery_urls = []
    for image_url in (main_images[:1] + product_images + real_shot_images):
        if image_url not in gallery_urls:
            gallery_urls.append(image_url)

    variants = []
    variant_rows = data.get("stanProducts")
    for variant in variant_rows if isinstance(variant_rows, list) else []:
        if not isinstance(variant, dict) or not variant.get("id"):
            continue
        vid = str(variant["id"])
        variant_invs = variant.get("invs")
        stock_checked = vid in inventory_checked_vids or isinstance(variant_invs, list)
        variants.append({
            "variant_id": vid,
            "sku": str(variant.get("sku") or ""),
            "name": str(variant.get("nameen") or "")[:200],
            "attributes": str(variant.get("variantkey") or "")[:200],
            "price_usd": variant.get("nowPrice") or variant.get("sellprice"),
            "weight_g": variant.get("weight"),
            "image": next(iter(_safe_image_urls(variant.get("img") or variant.get("variantImage"))), ""),
            "inventory": inventory_by_vid.get(vid, variant_invs if isinstance(variant_invs, list) else []),
            "stock_checked": stock_checked,
        })
    return {
        "supplier": "CJdropshipping",
        "product_id": str(data.get("id") or ""),
        "name": product_name,
        "image": main_images[0] if main_images else "",
        "gallery": [{"src": image_url, "alt": product_name} for image_url in gallery_urls],
        "sale_status": str(data.get("saleStatus") or ""),
        "one_piece_dropshipping_enabled": data.get("isOnePsale"),
        "product_properties": data.get("propertyen") or "",
        "variants": variants,
        "variant_count": len(variants),
        "shipping_checked": False,
        "retail_price": None,
        "note": "Variant prices and inventory are read from CJ product detail. Sweden shipping, VAT, payment fees and target margin still require a separate freight quote and cost calculation.",
    }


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
        "rate_limit_cooldown_active": bool(_rate_limit_remaining()),
        "rate_limit_retry_after_seconds": _rate_limit_remaining(),
        "catalog_mode": "read_only",
        "order_creation_enabled": False,
        "supplier_payment_enabled": False,
        "live_store_sync_enabled": False,
    }


@router.get("/shipping-quote")
async def cj_shipping_quote(
    variant_id: str = Query(..., min_length=1, max_length=200),
    from_country_code: str = Query(..., pattern=r"^[A-Z]{2}$"),
    quantity: int = Query(1, ge=1, le=20),
    zip_code: str = Query("", max_length=20),
):
    """Read-only preliminary freight estimate to Sweden for one CJ variant."""
    payload = {
        "startCountryCode": from_country_code,
        "endCountryCode": "SE",
        "products": [{"quantity": quantity, "vid": variant_id.strip()}],
    }
    if zip_code.strip():
        payload["zip"] = zip_code.strip()
    try:
        variant_result = _cj_get(
            "/product/variant/queryByVid",
            {"vid": variant_id.strip(), "features": "enable_inventory"},
        )
        variant_data = variant_result.get("data") or {}
        available_origins = _available_variant_origins(variant_data)
        origin_row = next(
            (row for row in available_origins if row["country_code"] == from_country_code),
            None,
        )
        if origin_row is None:
            raise HTTPException(
                status_code=422,
                detail={
                    "message": "Selected origin has no verified positive stock for this CJ variant.",
                    "available_origins": available_origins,
                },
            )
        if quantity > origin_row["verified_stock"]:
            raise HTTPException(
                status_code=422,
                detail={
                    "message": "Requested quantity exceeds CJ verified stock at the selected origin.",
                    "verified_stock": origin_row["verified_stock"],
                    "requested_quantity": quantity,
                },
            )
        result = _cj_post("/logistic/freightCalculate", payload)
        options = _shipping_quote_rows(result.get("data"))
        return {
            "provider": "CJdropshipping",
            "mode": "read_only",
            "destination_country_code": "SE",
            "origin_country_code": from_country_code,
            "variant_id": variant_id.strip(),
            "quantity": quantity,
            "available_verified_origins": available_origins,
            "quote_type": "preliminary",
            "shipping_options": options,
            "shipping_checked": bool(options),
            "note": "Preliminary CJ freight estimate only. Origin is checked against CJ verified inventory first. Final logistics, postcode rules, taxes, customs fees, VAT and delivery availability must be confirmed with CJ's more accurate freight calculation before listing or ordering.",
        }
    except RuntimeError as error:
        message = str(error)
        if "credentials are not configured" in message:
            raise HTTPException(status_code=503, detail="CJ is not connected yet. Add CJ_API_KEY in Render Environment.") from error
        raise HTTPException(status_code=502, detail="CJ preliminary shipping quote failed. Check the variant and origin warehouse.") from error


@router.get("/products/{product_id}")
async def cj_product_detail(product_id: str):
    """Read product variants and inventory from CJ; never publishes or orders."""
    if not product_id.strip() or len(product_id) > 200:
        raise HTTPException(status_code=400, detail="Invalid CJ product ID.")
    try:
        result = _cj_post("/product/productDetail/query", {"id": product_id.strip()})
        data = result.get("data") or {}
        product = _product_detail_row(data)
        if not product["product_id"]:
            raise RuntimeError("CJ product detail did not include a product ID.")
        return {"provider": "CJdropshipping", "mode": "read_only", "product": product}
    except RuntimeError as error:
        message = str(error)
        if "credentials are not configured" in message:
            raise HTTPException(status_code=503, detail="CJ is not connected yet. Add CJ_API_KEY in Render Environment.") from error
        raise HTTPException(status_code=502, detail="CJ product detail request failed. Check CJ credentials and product visibility.") from error


@router.get("/products")
async def cj_search_products(
    keyword: str = Query(..., min_length=2, max_length=80),
    page: int = Query(1, ge=1, le=100),
    size: int = Query(20, ge=1, le=30),
    warehouse_country_code: str = Query("", pattern=r"^([A-Z]{2})?$"),
    verified_only: bool = Query(True),
):
    """Search the CJ catalog. Defaults to verified warehouse inventory only."""
    try:
        params = {"keyWord": keyword.strip(), "page": page, "size": size, "features": "enable_category"}
        if verified_only:
            # CJ listV2: 1 = verified warehouse inventory; 2 = unverified factory stock.
            params["verifiedWarehouse"] = 1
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
            "verified_only": verified_only,
            "verified_warehouse_filter": 1 if verified_only else None,
            "total_records": data.get("totalRecords", 0) if isinstance(data, dict) else 0,
            "products": products,
            "note": "listV2 returns product IDs, not variant IDs. When verified_only is true, CJ filters to verified warehouse inventory; variant-level stock and Sweden shipping must still be checked separately before publication.",
        }
    except RuntimeError as error:
        message = str(error)
        if "credentials are not configured" in message:
            raise HTTPException(status_code=503, detail="CJ is not connected yet. Add CJ_API_KEY in Render Environment.") from error
        if _is_rate_limit_error(error) or _rate_limit_remaining():
            raise HTTPException(
                status_code=429,
                detail={
                    "message": "CJ rate limit reached. Catalog requests are paused to protect the connection.",
                    "retry_after_seconds": _rate_limit_remaining(),
                    "credentials_exposed": False,
                },
            ) from error
        diagnostic = _safe_cj_error(error)
        raise HTTPException(
            status_code=502,
            detail={
                "message": "CJ catalog request failed.",
                "cj_error_code": diagnostic["code"],
                "cj_error_message": diagnostic["message"],
                "credentials_exposed": False,
            },
        ) from error
