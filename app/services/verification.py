"""Email verification codes: issue, deliver and check six-digit one-time codes."""

from __future__ import annotations

import hmac
import secrets
from datetime import timedelta

from fastapi import HTTPException, status
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.security import aware, hash_token, utcnow
from app.models import EmailVerificationCode, User
from app.services.email import send_email


def _new_code() -> str:
    return f"{secrets.randbelow(1_000_000):06d}"


def _latest(db: Session, user: User) -> EmailVerificationCode | None:
    return db.scalar(
        select(EmailVerificationCode)
        .where(EmailVerificationCode.user_id == user.id)
        .order_by(EmailVerificationCode.created_at.desc())
        .limit(1)
    )


def issue_code(db: Session, user: User, *, enforce_cooldown: bool = True) -> str:
    """Create a fresh code (invalidating earlier ones), email it, and return it.

    The caller commits. Raises EmailDeliveryError if the provider refuses the message.
    """
    settings = get_settings()
    now = utcnow()
    latest = _latest(db, user)
    if enforce_cooldown and latest is not None:
        wait = settings.email_code_resend_seconds - (now - aware(latest.created_at)).total_seconds()
        if wait > 0:
            raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, f"Please wait {int(wait) + 1} seconds before requesting a new code")

    db.execute(
        update(EmailVerificationCode)
        .where(EmailVerificationCode.user_id == user.id, EmailVerificationCode.used_at.is_(None))
        .values(used_at=now)
    )
    code = _new_code()
    db.add(
        EmailVerificationCode(
            user_id=user.id,
            code_hash=hash_token(code),
            expires_at=now + timedelta(minutes=settings.email_code_minutes),
            created_at=now,
        )
    )
    db.flush()

    minutes = settings.email_code_minutes
    send_email(
        to=user.email,
        to_name=user.name,
        subject=f"Your Koresha verification code: {code}",
        text=(
            f"Hello {user.first_name},\n\n"
            f"Your Koresha verification code is {code}.\n"
            f"It expires in {minutes} minutes. If you didn't create a Koresha account, ignore this email.\n"
        ),
        html=(
            f"<p>Hello {user.first_name},</p>"
            f"<p>Your Koresha verification code is:</p>"
            f'<p style="font-size:28px;font-weight:700;letter-spacing:6px">{code}</p>'
            f"<p>It expires in {minutes} minutes. If you didn't create a Koresha account, ignore this email.</p>"
        ),
    )
    return code


def verify_code(db: Session, user: User, code: str) -> None:
    """Mark the user's email verified if `code` matches their latest unused, unexpired code."""
    settings = get_settings()
    if user.email_verified:
        return
    now = utcnow()
    record = _latest(db, user)
    invalid = HTTPException(status.HTTP_400_BAD_REQUEST, "That code is incorrect or has expired. Request a new one.")
    if record is None or record.used_at is not None or aware(record.expires_at) < now:
        raise invalid
    if record.attempts >= settings.email_code_max_attempts:
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "Too many incorrect attempts. Request a new code.")

    if not hmac.compare_digest(record.code_hash, hash_token(code.strip())):
        record.attempts += 1
        db.commit()
        left = settings.email_code_max_attempts - record.attempts
        if left <= 0:
            raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "Too many incorrect attempts. Request a new code.")
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"That code is incorrect. {left} attempt{'s' if left != 1 else ''} left.")

    record.used_at = now
    user.email_verified_at = now
