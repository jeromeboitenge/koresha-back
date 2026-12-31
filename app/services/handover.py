"""Proof of who has the device: a code when the customer hands it over, another when they get it back.

The customer sees the code; the technician types it in while they are together. The codes are derived
from the server's secret, so nothing usable is stored. After a few wrong tries the customer must ask
for a new code, so a technician can't guess the one that says the device was returned.
"""

from __future__ import annotations

import hashlib
import hmac

from app.core.config import get_settings
from app.core.enums import RequestStatus, ServiceMode
from app.models import RepairRequest

RECEIVED, RETURNED = "received", "returned"
MAX_FAILURES = 5


def next_stage(req: RepairRequest, redoing: bool = False) -> str | None:
    """What can be confirmed now: the technician receiving the device, the customer getting it back, or
    nothing. While a free second repair is due (redoing), a completed job can receive the device again."""
    if req.returned_at is not None:
        return None
    if req.received_at is not None:
        return RETURNED
    if req.service_mode == ServiceMode.ON_SITE:
        return None  # the device never leaves the customer
    return RECEIVED if redoing or req.status in (RequestStatus.ACCEPTED, RequestStatus.IN_PROGRESS) else None


def code_for(req: RepairRequest, stage: str) -> str:
    message = f"handover:{req.id}:{stage}:{req.code_version}".encode()
    digest = hmac.new(get_settings().secret_key.encode(), message, hashlib.sha256).digest()
    return f"{int.from_bytes(digest[:8]) % 1_000_000:06d}"


def is_locked(req: RepairRequest) -> bool:
    return req.code_failures >= MAX_FAILURES


def check_code(req: RepairRequest, stage: str, code: str) -> bool:
    """Compare a typed code, counting wrong tries (no commit)."""
    if hmac.compare_digest(code_for(req, stage), code):
        req.code_failures = 0
        return True
    req.code_failures += 1
    return False


def new_code(req: RepairRequest) -> None:
    req.code_version += 1
    req.code_failures = 0
