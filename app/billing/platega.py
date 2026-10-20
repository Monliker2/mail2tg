"""Platega payment client (create link + status) — thin sync wrapper.

Blocking on purpose (urllib): call from async code via run_in_executor.
No extra dependency beyond the stdlib.
"""
from __future__ import annotations

import json
import urllib.error
import urllib.request

from app.config import get_settings


class PlategaError(Exception):
    """Any non-2xx / malformed response from the Platega API."""


def _headers() -> dict[str, str]:
    s = get_settings()
    return {
        "X-MerchantId": s.PLATEGA_MERCHANT_ID,
        "X-Secret": s.PLATEGA_SECRET,
        "Content-Type": "application/json",
        "User-Agent": "mail2tg/1.0",
    }


def _post(path: str, body: dict, timeout: float = 15.0) -> dict:
    s = get_settings()
    url = s.PLATEGA_BASE_URL.rstrip("/") + path
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers=_headers(),
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:300]
        raise PlategaError(f"HTTP {e.code}: {detail}") from e
    except (urllib.error.URLError, TimeoutError) as e:
        raise PlategaError(str(e)) from e


def _get(path: str, timeout: float = 15.0) -> dict:
    s = get_settings()
    url = s.PLATEGA_BASE_URL.rstrip("/") + path
    req = urllib.request.Request(url, headers=_headers(), method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raise PlategaError(f"HTTP {e.code}") from e
    except (urllib.error.URLError, TimeoutError) as e:
        raise PlategaError(str(e)) from e


def enabled() -> bool:
    s = get_settings()
    return bool(s.PLATEGA_MERCHANT_ID and s.PLATEGA_SECRET)


def create_payment_link(
    *, amount_cents: int, description: str, payload: str, return_url: str | None
) -> dict:
    """POST v2/transaction/process → {transactionId, url, status, ...}.

    `payload` is echoed back in the webhook/status response — we pack
    tg_id:plan_id there (base64) so the callback is self-describing.
    """
    body: dict = {
        "paymentDetails": {
            # Platega amounts are RUB rubles → integer kopecks where
            # 100 = 1 ₽ (amount 500 in docs examples = 5 ₽, so unit is kopecks).
            "amount": int(amount_cents),
            "currency": "RUB",
        },
        "description": description[:255],
        "payload": payload,
    }
    if return_url:
        body["return"] = return_url
    data = _post("/v2/transaction/process", body)
    url = data.get("url") or ""
    txn = data.get("transactionId") or ""
    if not (url and txn):
        raise PlategaError(f"плохой ответ API: {str(data)[:200]}")
    return {"transactionId": txn, "url": url, "status": data.get("status", "PENDING")}


def get_transaction_status(txn_id: str) -> dict:
    """GET /transaction/{id} → {id, status, payload, ...}."""
    return _get(f"/transaction/{txn_id}")
