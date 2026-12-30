"""Delete sign-in records that are no longer needed, so the tables behind every request stay small."""

from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import delete, or_, select
from sqlalchemy.orm import Session

from app.core.security import utcnow
from app.models import EmailVerificationCode, PasswordResetToken, RefreshToken, UserSession

KEEP_SESSIONS = timedelta(days=30)  # ended sessions, for looking into a suspicious sign-in
KEEP_TOKENS = timedelta(days=7)  # used refresh tokens (replaying one within this time ends the session)


def purge_expired(db: Session, now: datetime | None = None) -> int:
    """Remove long-ended sessions, used refresh tokens and old email codes. Commits."""
    now = now or utcnow()
    ended = select(UserSession.id).where(or_(UserSession.expires_at < now - KEEP_SESSIONS, UserSession.revoked_at < now - KEEP_SESSIONS))
    old = now - KEEP_TOKENS
    removed = 0
    for statement in (
        delete(RefreshToken).where(or_(RefreshToken.session_id.in_(ended), RefreshToken.consumed_at < old)),
        delete(UserSession).where(UserSession.id.in_(ended)),
        delete(EmailVerificationCode).where(EmailVerificationCode.expires_at < old),
        delete(PasswordResetToken).where(PasswordResetToken.expires_at < old),
    ):
        removed += db.execute(statement.execution_options(synchronize_session=False)).rowcount
    db.commit()
    return removed
