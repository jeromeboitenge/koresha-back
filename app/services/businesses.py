"""Who belongs to which business, and what that lets them see."""

from __future__ import annotations

import uuid

from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from app.models import Device, OrganizationMember, User

OWNER, STAFF = "owner", "staff"


def membership(db: Session, user: User) -> OrganizationMember | None:
    return db.get(OrganizationMember, user.id)


def owned_organization_id(db: Session, user: User) -> uuid.UUID | None:
    """The business this person runs, if any: they may see all of its repairs."""
    member = membership(db, user)
    return member.organization_id if member and member.role == OWNER else None


def can_use_device(db: Session, device: Device, user: User) -> bool:
    if device.owner_id == user.id:
        return True
    member = membership(db, user)
    return member is not None and device.organization_id == member.organization_id


def request_links(db: Session, user: User, device_id: str | None, for_business: bool) -> tuple[uuid.UUID | None, uuid.UUID | None]:
    """The saved device and the business a new repair belongs to, after checking the customer may use them."""
    member = membership(db, user)
    if for_business and member is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "You are not part of a business account")
    if not device_id:
        return None, member.organization_id if for_business and member else None
    try:
        device = db.get(Device, uuid.UUID(device_id))
    except ValueError:
        device = None
    if device is None or not can_use_device(db, device, user):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Device not found")
    # A business's device is always repaired for the business.
    if device.organization_id is not None:
        return device.id, device.organization_id
    return device.id, member.organization_id if for_business and member else None
