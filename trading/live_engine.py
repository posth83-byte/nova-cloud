"""Fail-closed coordinator for journal-first Kraken Spot order submission.

This module deliberately does not choose trades. Strategy code must first
produce a risk-approved intent; this coordinator guarantees that the intent
is durable before a single exchange submission and is never blindly retried.
"""
from __future__ import annotations

import time
import uuid
from decimal import Decimal
from typing import Any

from trading.kraken_private import (
    KrakenPrivateAPIError,
    lookup_order_by_client_id,
    submit_limit_order,
    query_order_by_txid,
)
from trading.live_store import (
    LiveStoreError,
    create_order_intent,
    get_order_intent,
    update_order_intent,
)


class LiveExecutionError(RuntimeError):
    """A fail-closed live execution or reconciliation error."""


def execute_journaled_limit_order(
    *, pair: str, side: str, volume: Decimal, price: Decimal,
    pair_symbol: str | None = None, base_asset: str | None = None,
) -> dict[str, Any]:
    """Persist unique intent, then submit exactly once; ambiguous outcomes stop."""
    intent_id = str(uuid.uuid4())
    client_order_id = uuid.uuid4().hex
    # This durable insert must succeed before Kraken can receive an order.
    create_order_intent(
        intent_id=intent_id,
        client_order_id=client_order_id,
        pair=pair,
        side=side,
        volume=format(volume, "f"),
        limit_price=format(price, "f"),
        pair_symbol=pair_symbol,
        base_asset=base_asset,
    )
    update_order_intent(client_order_id, status="submitting")
    try:
        result = submit_limit_order(
            pair=pair, side=side, volume=volume, price=price,
            client_order_id=client_order_id,
        )
    except KrakenPrivateAPIError as exc:
        # A timeout may happen after Kraken accepted the order. Never retry here.
        try:
            update_order_intent(
                client_order_id, status="unknown",
                exchange_result={"error_type": type(exc).__name__},
            )
        except LiveStoreError as journal_exc:
            raise LiveExecutionError(
                "Orderutfallet är osäkert och journalen kunde inte uppdateras; stoppa all handel."
            ) from journal_exc
        raise LiveExecutionError(
            "Orderutfallet är osäkert. Ordern får endast stämmas av, aldrig skickas om."
        ) from exc
    txid = str(result["txid"])
    # Kraken can acknowledge an IOC before QueryOrders exposes its final
    # state. Poll read-only for a short bounded interval; never resubmit.
    order = None
    try:
        for attempt in range(6):
            order = query_order_by_txid(txid)
            status = str((order or {}).get("status") or "").lower()
            if order is not None and status in {"closed", "canceled", "expired"}:
                break
            if attempt < 5:
                time.sleep(0.5)
    except KrakenPrivateAPIError:
        update_order_intent(
            client_order_id, status="unknown", txid=txid,
            exchange_result={"accepted_response": True, "reconciliation": "unavailable"},
        )
        return {
            "accepted": True, "status": "unknown",
            "client_order_id": client_order_id, "txid": txid,
            "pair": pair, "side": side, "resubmit": False,
        }
    if order is None:
        update_order_intent(
            client_order_id, status="unknown", txid=txid,
            exchange_result={"accepted_response": True, "reconciliation": "not_yet_visible"},
        )
        return {
            "accepted": True, "status": "unknown",
            "client_order_id": client_order_id, "txid": txid,
            "pair": pair, "side": side, "resubmit": False,
        }
    order_flags = {
        flag.strip().lower()
        for flag in str(order.get("oflags") or "").split(",")
        if flag.strip()
    }
    if "fciq" not in order_flags:
        update_order_intent(
            client_order_id, status="unknown", txid=txid,
            exchange_result={"reconciliation": "fee_currency_not_confirmed"},
        )
        raise LiveExecutionError(
            "Kraken bekräftade inte avgift i EUR. Ordern stoppas för manuell avstämning."
        )
    order_status = str(order.get("status") or "").lower()
    if order_status not in {"closed", "canceled", "expired"}:
        update_order_intent(
            client_order_id, status="unknown", txid=txid,
            exchange_result={"status": order_status, "reconciliation": "not_final"},
        )
        return {
            "accepted": True, "status": "unknown",
            "client_order_id": client_order_id, "txid": txid,
            "pair": pair, "side": side, "resubmit": False,
        }
    update_order_intent(
        client_order_id, status="closed", txid=txid,
        exchange_result={
            "status": order_status,
            "vol_exec": str(order.get("vol_exec") or "0"),
            "cost": str(order.get("cost") or "0"),
            "fee": str(order.get("fee") or "0"),
        },
    )
    return {
        "accepted": True,
        "status": "closed",
        "client_order_id": client_order_id,
        "txid": txid,
        "pair": pair,
        "side": side,
        "vol_exec": str(order.get("vol_exec") or "0"),
        "cost": str(order.get("cost") or "0"),
        "fee": str(order.get("fee") or "0"),
        "mode": "live_spot",
    }


def reconcile_order_intent(client_order_id: str) -> dict[str, Any]:
    """Look up an existing intent at Kraken; this function can never submit."""
    intent = get_order_intent(client_order_id)
    if not intent:
        raise LiveExecutionError("Orderavsikten saknas i den permanenta journalen.")
    if intent.get("status") in {"closed", "reconciled", "rejected"}:
        return {"status": intent["status"], "client_order_id": client_order_id}
    try:
        if intent.get("txid"):
            order = query_order_by_txid(str(intent["txid"]))
        else:
            order = lookup_order_by_client_id(client_order_id)
    except KrakenPrivateAPIError as exc:
        raise LiveExecutionError(
            "Kraken kunde inte stämma av ordern. Ingen ny order skickas."
        ) from exc
    if order is None:
        # Absence is not proof of non-submission after a network timeout.
        update_order_intent(client_order_id, status="unknown")
        return {"status": "unknown", "client_order_id": client_order_id, "resubmit": False}
    order_flags = {
        flag.strip().lower()
        for flag in str(order.get("oflags") or "").split(",")
        if flag.strip()
    }
    if "fciq" not in order_flags:
        update_order_intent(
            client_order_id, status="unknown",
            exchange_result={"reconciliation": "fee_currency_not_confirmed"},
        )
        raise LiveExecutionError(
            "Avgiftsvalutan kunde inte bekräftas. Ingen ny order skickas."
        )
    status = str(order.get("status") or "").lower()
    journal_status = "closed" if status in {"closed", "canceled", "expired"} else "accepted"
    update_order_intent(
        client_order_id, status=journal_status, txid=str(order.get("txid") or ""),
        exchange_result={
            "status": status,
            "vol_exec": str(order.get("vol_exec") or "0"),
            "cost": str(order.get("cost") or "0"),
            "fee": str(order.get("fee") or "0"),
        },
    )
    return {
        "status": journal_status,
        "client_order_id": client_order_id,
        "txid": str(order.get("txid") or ""),
        "vol_exec": str(order.get("vol_exec") or "0"),
        "cost": str(order.get("cost") or "0"),
        "fee": str(order.get("fee") or "0"),
        "resubmit": False,
    }
