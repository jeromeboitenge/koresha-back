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
from app.services.email_templates import EmailContent, render
from app.services.notify_email import site_url


class CodeCooldown(Exception):
    """A code was sent too recently; `wait` seconds remain."""

    def __init__(self, wait: int):
        super().__init__(f"wait {wait}s")
        self.wait = wait


def _code_email(purpose: str, user: User, code: str, minutes: int) -> EmailContent:
    if purpose == CodePurpose.RESET_PASSWORD:
        return EmailContent(
            subject=f"{code} is your Koresha password reset code",
            preheader=f"Use {code} to choose a new password. It expires in {minutes} minutes.",
            heading="Reset your password",
            greeting_name=user.first_name,
            paragraphs=["We received a request to reset the password for your Koresha account. Enter this code to choose a new one:"],
            code=code,
            code_caption=f"Expires in {minutes} minutes · use it once",
            footnote=(
                "Didn't ask for this? Ignore this email: your password stays the same. "
                "Never share this code; Koresha will never ask you for it."
            ),
            reason="You're receiving this because a password reset was requested for your Koresha account.",
        )
    return EmailContent(
        subject=f"{code} is your Koresha verification code",
        preheader=f"Enter {code} to confirm your email. It expires in {minutes} minutes.",
        heading="Confirm your email",
        greeting_name=user.first_name,
        paragraphs=["Welcome to Koresha! Enter this code to confirm your email address and continue setting up your account:"],
        code=code,
        code_caption=f"Expires in {minutes} minutes · use it once",
        footnote="Didn't create a Koresha account? You can safely ignore this email.",
        reason="You're receiving this because this email address was used to create a Koresha account.",
    )


def _new_code() -> str:
    return f"{secrets.randbelow(1_000_000):06d}"


def _latest(db: Session, user: User, purpose: str, *, lock: bool = False) -> EmailVerificationCode | None:
    stmt = (
        select(EmailVerificationCode)
        .where(EmailVerificationCode.user_id == user.id, EmailVerificationCode.purpose == purpose)
        .order_by(EmailVerificationCode.created_at.desc())
        .limit(1)
    )
    return db.scalar(stmt.with_for_update() if lock else stmt)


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

    email = render(_code_email(purpose, user, code, settings.email_code_minutes), site_url())
    send_email(to=user.email, to_name=user.name, subject=email.subject, text=email.text, html=email.html)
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
    # Locked, so guesses sent at the same time are counted one by one.
    record = _latest(db, user, purpose, lock=True) if user is not None else None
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
