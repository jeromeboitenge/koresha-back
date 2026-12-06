"""One-time email codes: issue, deliver and check six-digit codes.

Each code has a purpose (confirm an email address, or reset a password) and only works for that
purpose. Codes expire, allow a limited number of wrong guesses, and only their hash is stored.
"""

from __future__ import annotations

import hmac
import secrets
from datetime import timedelta

from fastapi import HTTPException, status
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.security import aware, hash_token, utcnow
from app.models import CodePurpose, EmailVerificationCode, User
from app.services.email import send_email


class CodeCooldown(Exception):
    """A code was sent too recently; `wait` seconds remain."""

    def __init__(self, wait: int):
        super().__init__(f"wait {wait}s")
        self.wait = wait


_EMAIL_COPY = {
    CodePurpose.VERIFY_EMAIL: (
        "Your Koresha verification code: {code}",
        "Your Koresha verification code is",
        "If you didn't create a Koresha account, ignore this email.",
    ),
    CodePurpose.RESET_PASSWORD: (
        "Your Koresha password reset code: {code}",
        "Use this code to reset your Koresha password:",
        "If you didn't ask to reset your password, ignore this email; your password stays the same.",
    ),
}


def _new_code() -> str:
    return f"{secrets.randbelow(1_000_000):06d}"


def _latest(db: Session, user: User, purpose: str) -> EmailVerificationCode | None:
    return db.scalar(
        select(EmailVerificationCode)
        .where(EmailVerificationCode.user_id == user.id, EmailVerificationCode.purpose == purpose)
        .order_by(EmailVerificationCode.created_at.desc())
        .limit(1)
    )


def issue_code(db: Session, user: User, purpose: str = CodePurpose.VERIFY_EMAIL, *, enforce_cooldown: bool = True) -> str:
    """Create a fresh code (invalidating earlier ones of this purpose), email it, and return it.

    The caller commits. Raises CodeCooldown if one was sent too recently, and EmailDeliveryError if
    the provider refuses the message.
    """
    settings = get_settings()
    now = utcnow()
    latest = _latest(db, user, purpose)
    if enforce_cooldown and latest is not None:
        wait = settings.email_code_resend_seconds - (now - aware(latest.created_at)).total_seconds()
        if wait > 0:
            raise CodeCooldown(int(wait) + 1)

    db.execute(
        update(EmailVerificationCode)
        .where(
            EmailVerificationCode.user_id == user.id,
            EmailVerificationCode.purpose == purpose,
            EmailVerificationCode.used_at.is_(None),
        )
        .values(used_at=now)
    )
    code = _new_code()
    db.add(
        EmailVerificationCode(
            user_id=user.id,
            purpose=purpose,
            code_hash=hash_token(code),
            expires_at=now + timedelta(minutes=settings.email_code_minutes),
            created_at=now,
        )
    )
    db.flush()

    subject, intro, footer = _EMAIL_COPY[purpose]
    minutes = settings.email_code_minutes
    send_email(
        to=user.email,
        to_name=user.name,
        subject=subject.format(code=code),
        text=f"Hello {user.first_name},\n\n{intro} {code}.\nIt expires in {minutes} minutes. {footer}\n",
        html=(
            f"<p>Hello {user.first_name},</p>"
            f"<p>{intro}</p>"
            f'<p style="font-size:28px;font-weight:700;letter-spacing:6px">{code}</p>'
            f"<p>It expires in {minutes} minutes. {footer}</p>"
        ),
    )
    return code


INVALID_CODE = "That code is incorrect or has expired. Request a new one."
TOO_MANY_ATTEMPTS = "Too many incorrect attempts. Request a new code."


def consume_code(db: Session, user: User | None, code: str, purpose: str) -> None:
    """Accept `code` if it matches the user's latest unused, unexpired code for `purpose`.

    Wrong guesses are counted (and committed) so the limit survives the error response. `user` may be
    None (unknown email on a reset), which fails exactly like a wrong code.
    """
    settings = get_settings()
    now = utcnow()
    record = _latest(db, user, purpose) if user is not None else None
    if record is None or record.used_at is not None or aware(record.expires_at) < now:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, INVALID_CODE)
    if record.attempts >= settings.email_code_max_attempts:
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, TOO_MANY_ATTEMPTS)

    if not hmac.compare_digest(record.code_hash, hash_token(code.strip())):
        record.attempts += 1
        db.commit()
        left = settings.email_code_max_attempts - record.attempts
        if left <= 0:
            raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, TOO_MANY_ATTEMPTS)
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"That code is incorrect. {left} attempt{'s' if left != 1 else ''} left.")

    record.used_at = now


def verify_code(db: Session, user: User, code: str) -> None:
    """Mark the user's email verified if `code` is their current email-verification code."""
    if user.email_verified:
        return
    consume_code(db, user, code, CodePurpose.VERIFY_EMAIL)
    user.email_verified_at = utcnow()
