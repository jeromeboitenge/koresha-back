from fastapi import APIRouter, HTTPException, status
from sqlalchemy import select

from app import schemas as s
from app.core.deps import DB, CurrentUser
from app.core.enums import UserRole
from app.models import User
from app.services.core import user_out

router = APIRouter(prefix="/users", tags=["account"])

PREFERENCE_KEYS = {"requestUpdates", "messages", "reminders", "marketing", "twoFactor"}


@router.patch("/me", response_model=s.UserOut)
def update_me(data: s.ProfileUpdateIn, user: CurrentUser, db: DB):
    if data.full_name is not None:
        first, _, last = data.full_name.partition(" ")
        user.first_name, user.last_name = first.strip(), last.strip()
    if data.email is not None and data.email != user.email:
        if db.scalar(select(User.id).where(User.email == data.email)):
            raise HTTPException(status.HTTP_409_CONFLICT, "That email is already in use")
        user.email = data.email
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
    db.commit()
    db.refresh(user)
    return user_out(user)
