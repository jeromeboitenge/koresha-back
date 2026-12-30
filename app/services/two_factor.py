"""Two-factor sign-in: a 6-digit code from an authenticator app (TOTP, RFC 6238) or a recovery code.

The authenticator secret isn't stored: it is derived from SECRET_KEY and a random value on the
account, so a leaked database alone can't produce codes. Changing SECRET_KEY therefore breaks existing
authenticator entries; recovery codes keep working.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets
import time
from urllib.parse import quote

import segno
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.security import hash_token
from app.models import User

ISSUER = "Koresha"
STEP = 30  # seconds
DRIFT = 1  # also accept the previous and next code: phone clocks are never exact
RECOVERY_CODES = 10
_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"  # no look-alikes


def _key(user: User) -> bytes:
    message = f"two-factor:{user.id}:{user.two_factor_nonce}".encode()
    return hmac.new(get_settings().secret_key.encode(), message, hashlib.sha256).digest()[:20]


def totp(key: bytes, step: int) -> str:
    digest = hmac.new(key, step.to_bytes(8, "big"), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    number = int.from_bytes(digest[offset : offset + 4], "big") & 0x7FFFFFFF
    return f"{number % 1_000_000:06d}"


def current_code(user: User, at: float | None = None) -> str:
    return totp(_key(user), int((time.time() if at is None else at) // STEP))


def start_setup(user: User) -> tuple[str, str]:
    """A new secret for the authenticator app: (key to type in, QR code image). Not active until confirmed."""
    user.two_factor_nonce = secrets.token_hex(16)
    user.two_factor_last_step = None
    key = base64.b32encode(_key(user)).decode()
    link = f"otpauth://totp/{ISSUER}:{quote(user.email)}?secret={key}&issuer={ISSUER}"
    return key, segno.make(link, error="m").svg_data_uri(scale=5, border=2)


def new_recovery_codes(user: User) -> list[str]:
    """Fresh one-time codes for when the phone is lost. Only their hashes are kept."""
    codes = ["-".join("".join(secrets.choice(_ALPHABET) for _ in range(5)) for _ in range(2)) for _ in range(RECOVERY_CODES)]
    user.recovery_codes = [hash_token(c) for c in codes]
    return codes


def turn_off(user: User) -> None:
    user.two_factor_enabled_at = None
    user.two_factor_nonce = None
    user.two_factor_last_step = None
    user.recovery_codes = []


def check_code(db: Session, user: User, code: str, *, recovery: bool = True) -> bool:
    """Whether the code is right. Each code works once, even when sent twice at the same time (no commit)."""
    db.refresh(user, ["two_factor_nonce", "two_factor_last_step", "recovery_codes"], with_for_update={"of": User})
    if not user.two_factor_nonce:
        return False
    typed = re.sub(r"\s", "", code).lower()
    if re.fullmatch(r"\d{6}", typed):
        now = int(time.time() // STEP)
        for step in range(now - DRIFT, now + DRIFT + 1):
            if step > (user.two_factor_last_step or 0) and hmac.compare_digest(totp(_key(user), step), typed):
                user.two_factor_last_step = step
                return True
        return False
    hashed = hash_token(typed)
    if recovery and hashed in (user.recovery_codes or []):
        user.recovery_codes = [c for c in user.recovery_codes if c != hashed]
        return True
    return False
