import asyncio

import pytest
from fastapi import HTTPException

import nexora_store_api as api


def test_public_products_query_only_returns_active_rows(monkeypatch):
    captured = {}

    def fake_request(method, table, query="", payload=None, prefer=""):
        captured.update(method=method, table=table, query=query)
        return [{"id": "p1", "active": True}]

    monkeypatch.setattr(api, "_supabase_request", fake_request)
    result = asyncio.run(api.list_public_products())

    assert result["count"] == 1
    assert captured["method"] == "GET"
    assert captured["table"] == "products"
    assert "active=eq.true" in captured["query"]
    assert "supplier_product_url" not in captured["query"]


def test_admin_draft_requires_token(monkeypatch):
    monkeypatch.setenv("NEXORA_ADMIN_TOKEN", "expected-token")
    with pytest.raises(HTTPException) as exc:
        api._require_admin("wrong-token")
    assert exc.value.status_code == 401


def test_create_draft_always_forces_inactive(monkeypatch):
    monkeypatch.setenv("NEXORA_ADMIN_TOKEN", "expected-token")
    captured = {}

    def fake_request(method, table, query="", payload=None, prefer=""):
        captured.update(method=method, table=table, payload=payload, prefer=prefer)
        return [{"id": "p1", **payload}]

    monkeypatch.setattr(api, "_supabase_request", fake_request)
    draft = api.DraftProductCreate(
        slug="sample-item",
        name="Sample item",
        price_sek=199,
        image_url="https://example.com/image.jpg",
        supplier_product_url="https://supplier.example/item",
    )
    result = asyncio.run(api.create_product_draft(draft, "expected-token"))

    assert result["saved_as"] == "draft"
    assert captured["payload"]["active"] is False
    assert captured["payload"]["featured"] is False
    assert captured["method"] == "POST"


def test_rejects_non_https_product_images():
    with pytest.raises(HTTPException) as exc:
        api._validate_https_url("http://example.com/image.jpg", "image_url")
    assert exc.value.status_code == 422


def test_rejects_invalid_slug_before_database_write(monkeypatch):
    monkeypatch.setenv("NEXORA_ADMIN_TOKEN", "expected-token")
    draft = api.DraftProductCreate(slug="Bad Slug", name="Sample", price_sek=10)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(api.create_product_draft(draft, "expected-token"))
    assert exc.value.status_code == 422
