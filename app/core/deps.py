import uuid
from collections.abc import Callable
from datetime import timedelta
from typing import Annotated

import jwt
from fastapi import Depends, HTTPException, Request, status
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.db import get_db
from app.core.enums import AccountStatus, UserRole
from app.core.security import aware, decode_access_token, utcnow
from app.models import TechnicianProfile, User, UserSession

DB = Annotated[Session, Depends(get_db)]


def _unauthorized(detail: str = "Authentication required") -> HTTPException:
    return HTTPException(status.HTTP_401_UNAUTHORIZED, detail, headers={"WWW-Authenticate": "Bearer"})


# Support views are read-only. The only change they may make is ending themselves.
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
SUPPORT_VIEW_END_PATH = "/auth/support-view/end"


def support_viewer(request: Request) -> uuid.UUID | None:
    """The administrator looking at this account in a read-only support view, if any."""
    return getattr(request.state, "support_viewer_id", None)


def get_current_user(request: Request, db: DB) -> User:
    header = request.headers.get("authorization", "")
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise _unauthorized()
    try:
        payload = decode_access_token(token)
        user_id = uuid.UUID(payload["sub"])
        session_id = uuid.UUID(payload["sid"])
        actor = payload.get("act")
        viewer_id = uuid.UUID(actor["sub"]) if actor else None
    except (jwt.PyJWTError, ValueError, KeyError, TypeError) as exc:
        raise _unauthorized("Invalid or expired token") from exc
    if viewer_id is not None and request.method not in SAFE_METHODS and not request.url.path.endswith(SUPPORT_VIEW_END_PATH):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "This is a read-only support view: changes are turned off.")

    session = db.get(UserSession, session_id)
    if session is None or session.revoked_at is not None or session.user_id != user_id:
        raise _unauthorized("Session has ended")
    user = db.get(User, user_id)
    if user is None:
        raise _unauthorized()
    # Support may look at a suspended account (e.g. to review a report); the owner may not use it.
    if user.status != AccountStatus.ACTIVE and viewer_id is None:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "This account is suspended")

    now = utcnow()
    # Presence ("online") is derived from last_seen_at; throttle writes to once a minute. A support
    # view must not make the person look online.
    if viewer_id is None and (user.last_seen_at is None or now - aware(user.last_seen_at) > timedelta(minutes=1)):
        user.last_seen_at = now
        session.last_used_at = now
        db.commit()
    request.state.session_id = session_id
    request.state.support_viewer_id = viewer_id
    return user


CurrentUser = Annotated[User, Depends(get_current_user)]


def require_roles(*roles: UserRole) -> Callable[[User], User]:
    def dependency(user: CurrentUser) -> User:
        if user.role not in roles:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "You do not have access to this resource")
        return user

    return dependency


CustomerUser = Annotated[User, Depends(require_roles(UserRole.CUSTOMER))]


def require_verified_email(user: CurrentUser) -> User:
    """Taking actions (requests, messages, bookings, reviews) needs a confirmed email address."""
    if not user.email_verified:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "Confirm your email address first: enter the 6-digit code we emailed you.",
        )
    return user


def require_verified_customer(user: CustomerUser) -> User:
    return require_verified_email(user)


VerifiedUser = Annotated[User, Depends(require_verified_email)]
VerifiedCustomer = Annotated[User, Depends(require_verified_customer)]
TechnicianUser = Annotated[User, Depends(require_roles(UserRole.TECHNICIAN))]


def require_admin(user: CurrentUser) -> User:
    if user.role != UserRole.ADMIN:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "You do not have access to this resource")
    if get_settings().require_admin_two_factor and user.two_factor_enabled_at is None:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Turn on two-factor sign-in in Settings to use the admin tools.")
    return user


AdminUser = Annotated[User, Depends(require_admin)]


def get_technician_profile(user: TechnicianUser, db: DB) -> TechnicianProfile:
    profile = db.query(TechnicianProfile).filter(TechnicianProfile.user_id == user.id).one_or_none()
    if profile is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Technician profile not found")
    return profile


CurrentTechnician = Annotated[TechnicianProfile, Depends(get_technician_profile)]


def parse_uuid(value: str, what: str = "Resource") -> uuid.UUID:
    try:
        return uuid.UUID(value)
    except ValueError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"{what} not found") from exc
