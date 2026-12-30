"""Mobile Money payments for repairs.

Providers:
- "mtn_momo": MTN MoMo Collection API ("request to pay"). Koresha asks MTN to charge the customer's
  number; the customer approves on their phone (USSD prompt); Koresha then checks the status.
  https://momodeveloper.mtn.com/api-documentation
- "test": every payment succeeds at once, so the flow can be tried without a provider. Development only.
- "" (default): payments are off; customers pay the technician directly, as before.

A successful payment is held by Koresha until the customer confirms the repair; the technician
withdraws it through the usual payouts. If a dispute ends in a refund, the payment is marked
refund_due and an administrator sends the money back (MTN refunds need the separate Disbursement API).
"""

from __future__ import annotations

import base64
import json
import logging
import re
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass

from app.core.config import get_settings

log = logging.getLogger("koresha.payments")

PROVIDER_LABELS = {"mtn_momo": "MTN Mobile Money", "test": "Test payments"}
# Rwandan mobile numbers: 07X XXX XXXX, or 2507X XXX XXXX with the country code.
_RW_PHONE = re.compile(r"^(?:\+?250|0)?(7[2389]\d{7})$")


class PaymentError(RuntimeError):
    """The provider refused the request or could not be reached."""


@dataclass(frozen=True)
class ChargeResult:
    reference: str
    status: str  # "pending" | "succeeded" | "failed"
    reason: str | None = None


def provider() -> str:
    return get_settings().payments_provider


def enabled() -> bool:
    return provider() in PROVIDER_LABELS


def normalize_phone(value: str) -> str:
    """'078 123 4567' / '+250781234567' → '250781234567' (the MSISDN format MTN expects)."""
    digits = re.sub(r"[\s()-]", "", value)
    match = _RW_PHONE.match(digits)
    if not match:
        raise ValueError("Enter a Rwandan mobile number, e.g. 078 123 4567")
    return "250" + match.group(1)


def new_reference() -> str:
    """Our id for a payment at the provider, chosen before asking so it can always be looked up again."""
    return f"test-{uuid.uuid4()}" if provider() == "test" else str(uuid.uuid4())


def request_payment(*, reference: str, amount: int, currency: str, phone: str, external_id: str, note: str) -> ChargeResult:
    """Ask the customer's phone to approve a payment of `amount` (whole francs)."""
    if provider() == "test":
        return ChargeResult(reference=reference, status="succeeded")
    if provider() == "mtn_momo":
        return _mtn_request_to_pay(reference=reference, amount=amount, currency=currency, phone=phone, external_id=external_id, note=note)
    raise PaymentError("Payments are not enabled")


def check_payment(reference: str) -> ChargeResult:
    if provider() == "test" or reference.startswith("test-"):
        return ChargeResult(reference=reference, status="succeeded")
    if provider() == "mtn_momo":
        return _mtn_status(reference)
    raise PaymentError("Payments are not enabled")


# ------------------------------------------------------------------------------ MTN MoMo

_token: tuple[str, float] | None = None  # (access token, expiry as time.monotonic())


def _mtn_call(method: str, path: str, *, headers: dict[str, str], body: dict | None = None) -> tuple[int, dict]:
    settings = get_settings()
    request = urllib.request.Request(
        settings.mtn_momo_base_url.rstrip("/") + path,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Ocp-Apim-Subscription-Key": settings.mtn_momo_subscription_key, **headers},
        method=method,
    )
    if body is not None:
        request.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            raw = response.read()
            return response.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode(errors="replace")[:300]
        log.error("MTN MoMo %s %s answered %s: %s", method, path, exc.code, detail)
        raise PaymentError(f"MTN MoMo answered {exc.code}") from exc
    except (urllib.error.URLError, TimeoutError, ValueError) as exc:
        log.error("MTN MoMo unreachable: %s", exc)
        raise PaymentError("MTN MoMo unreachable") from exc


def _mtn_access_token() -> str:
    global _token
    if _token and _token[1] > time.monotonic():
        return _token[0]
    settings = get_settings()
    basic = base64.b64encode(f"{settings.mtn_momo_api_user}:{settings.mtn_momo_api_key}".encode()).decode()
    _, data = _mtn_call("POST", "/collection/token/", headers={"Authorization": f"Basic {basic}"})
    token = data.get("access_token")
    if not token:
        raise PaymentError("MTN MoMo did not return an access token")
    # Renew a minute early.
    _token = (token, time.monotonic() + max(int(data.get("expires_in", 3600)) - 60, 60))
    return token


def _mtn_headers(reference: str | None = None) -> dict[str, str]:
    headers = {
        "Authorization": f"Bearer {_mtn_access_token()}",
        "X-Target-Environment": get_settings().mtn_momo_environment,
    }
    if reference:
        headers["X-Reference-Id"] = reference
    return headers


def _mtn_request_to_pay(*, reference: str, amount: int, currency: str, phone: str, external_id: str, note: str) -> ChargeResult:
    settings = get_settings()
    status, _ = _mtn_call(
        "POST",
        "/collection/v1_0/requesttopay",
        headers=_mtn_headers(reference),
        body={
            "amount": str(amount),
            "currency": settings.mtn_momo_currency or currency,
            "externalId": external_id,
            "payer": {"partyIdType": "MSISDN", "partyId": phone},
            "payerMessage": note[:160],
            "payeeNote": note[:160],
        },
    )
    if status != 202:
        raise PaymentError(f"MTN MoMo answered {status}")
    return ChargeResult(reference=reference, status="pending")


_MTN_STATUS = {"SUCCESSFUL": "succeeded", "FAILED": "failed", "REJECTED": "failed", "TIMEOUT": "failed", "PENDING": "pending"}


def _mtn_status(reference: str) -> ChargeResult:
    _, data = _mtn_call("GET", f"/collection/v1_0/requesttopay/{reference}", headers=_mtn_headers())
    status = _MTN_STATUS.get(str(data.get("status", "PENDING")).upper(), "pending")
    reason = data.get("reason")
    if isinstance(reason, dict):  # older API versions send {"code": ..., "message": ...}
        reason = reason.get("message") or reason.get("code")
    return ChargeResult(reference=reference, status=status, reason=str(reason).replace("_", " ").lower() if reason else None)
