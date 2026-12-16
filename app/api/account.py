import logging

from fastapi import APIRouter, HTTPException, Query, Request, status
from sqlalchemy import delete, select

from app import schemas as s
from app.core.deps import DB, CurrentUser
from app.core.enums import ActivityTone, UserRole
from app.core.ratelimit import limiter
from app.core.security import utcnow, verify_password
from app.models import PushToken, User
from app.services.account_deletion import CannotDelete, delete_account
from app.services.core import log_activity, user_out
from app.services.email import EmailDeliveryError
from app.services.verification import issue_code

router = APIRouter(prefix="/users", tags=["account"])
log = logging.getLogger("koresha.account")

PREFERENCE_KEYS = {"requestUpdates", "messages", "reminders", "sms", "marketing", "twoFactor"}


@router.patch("/me", response_model=s.UserOut)
def update_me(data: s.ProfileUpdateIn, user: CurrentUser, db: DB):
    if data.full_name is not None:
        first, _, last = data.full_name.partition(" ")
        user.first_name, user.last_name = first.strip(), last.strip()
    email_changed = data.email is not None and data.email != user.email
    if email_changed:
        if db.scalar(select(User.id).where(User.email == data.email)):
            raise HTTPException(status.HTTP_409_CONFLICT, "That email is already in use")
        user.email = data.email
        # A new address is unproven until its owner enters the code we send to it. Without this,
        # anyone could claim an address they don't own (including MAIN_ADMIN_EMAIL).
        user.email_verified_at = None
    if data.phone is not None:
        user.phone = data.phone.strip() or None
    if data.city is not None:
        user.city = data.city.strip() or None
    if data.bio is not None and user.role == UserRole.TECHNICIAN and user.technician:
        user.technician.bio = data.bio.strip()
    if data.preferences is not None:
        unknown = set(data.preferences) - PREFERENCE_KEYS
        if unknown:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"Unknown preferences: {', '.join(sorted(unknown))}")
        user.preferences = {**(user.preferences or {}), **data.preferences}
    if email_changed:
        try:
            issue_code(db, user, enforce_cooldown=False)
        except EmailDeliveryError:
            # Keep the change: they can ask for a new code from the verification banner.
            log.exception("Could not send the verification email to user %s", user.id)
    db.commit()
    db.refresh(user)
    return user_out(user)


@router.put("/me/push-token", response_model=s.Ok)
def register_push_token(data: s.PushTokenIn, user: CurrentUser, db: DB):
    """The mobile app registers its Expo push token after sign-in. A phone that changes hands
    (sign-out, sign-in as someone else) moves its token to the new account."""
    existing = db.scalar(select(PushToken).where(PushToken.token == data.token))
    if existing:
        existing.user_id, existing.platform, existing.last_seen_at = user.id, data.platform, utcnow()
    else:
        db.add(PushToken(user_id=user.id, token=data.token, platform=data.platform))
    db.commit()
    return s.Ok(message="Push notifications are on for this device")


@router.delete("/me/push-token", response_model=s.Ok)
def remove_push_token(user: CurrentUser, db: DB, token: str = Query(min_length=10, max_length=255)):
    """Called by the app when signing out, so the phone stops receiving this account's pushes."""
    db.execute(delete(PushToken).where(PushToken.user_id == user.id, PushToken.token == token))
    db.commit()
    return s.Ok(message="Push notifications are off for this device")


@router.post("/me/delete", response_model=s.Ok)
@limiter.limit("5/hour")
def delete_me(request: Request, data: s.DeleteAccountIn, user: CurrentUser, db: DB):
    """Permanently delete the signed-in account (asks for the password again)."""
    if not verify_password(data.password, user.password_hash):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "That password is incorrect")
    role = user.role.value
    try:
        delete_account(db, user)
    except CannotDelete as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    log_activity(db, "account_deleted", "Account deleted", f"A {role} deleted their account.", ActivityTone.RED)
    db.commit()
    log.info("Account %s deleted by its owner", user.id)
    return s.Ok(message="Your account has been deleted")
