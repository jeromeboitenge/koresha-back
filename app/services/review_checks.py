"""Spots reviews that may not come from a real customer, before they count.

No single sign proves anything (a family shares a phone, a shop shares its Wi-Fi), so each has a
weight and only a combination holds a review back. A held review isn't public and doesn't change the
rating until an administrator approves it.
"""

from __future__ import annotations

import re
from datetime import timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.security import aware, utcnow
from app.models import RepairRequest, Review, User, UserSession
from app.services.accounts import SUPPORT_VIEW_AGENT

HOLD_FROM = 3
QUICK = timedelta(minutes=15)
NEW_ACCOUNT = timedelta(days=1)
LOOK_BACK = timedelta(days=30)
MANY_REVIEWS = 3


def _phone(user: User) -> str:
    return re.sub(r"\D", "", user.phone or "")[-9:]


def same_phone(a: User, b: User) -> bool:
    return len(_phone(a)) == 9 and _phone(a) == _phone(b)


def _addresses(db: Session, user: User) -> set[str]:
    rows = db.execute(
        select(UserSession.ip_address, UserSession.user_agent).where(
            UserSession.user_id == user.id, UserSession.created_at >= utcnow() - LOOK_BACK, UserSession.ip_address.is_not(None)
        )
    )
    return {ip for ip, agent in rows if not (agent or "").startswith(SUPPORT_VIEW_AGENT)}


def suspicious_signs(db: Session, req: RepairRequest) -> list[tuple[int, str]]:
    """(weight, what an administrator reads) for each sign found on this repair."""
    customer, technician = req.customer, req.technician.user
    signs = []
    if same_phone(customer, technician):
        signs.append((3, "customer and technician have the same phone number"))
    if _addresses(db, customer) & _addresses(db, technician):
        signs.append((1, "both signed in from the same internet address"))
    if req.completed_at and aware(req.completed_at) - aware(req.created_at) < QUICK:
        signs.append((1, "repair finished within 15 minutes of the request"))
    if aware(req.created_at) - aware(customer.created_at) < NEW_ACCOUNT:
        signs.append((1, "customer account created just before the repair"))
    earlier = db.scalar(
        select(func.count(Review.id)).where(
            Review.customer_id == customer.id, Review.technician_id == req.technician_id, Review.created_at >= utcnow() - LOOK_BACK
        )
    )
    if (earlier or 0) >= MANY_REVIEWS:
        signs.append((2, f"{earlier} reviews of this technician by the same customer in 30 days"))
    return signs


def reason_to_hold(db: Session, req: RepairRequest) -> str | None:
    if not get_settings().review_checks_enabled:
        return None
    signs = suspicious_signs(db, req)
    if sum(weight for weight, _ in signs) < HOLD_FROM:
        return None
    return ("Automatic check: " + "; ".join(text for _, text in signs))[:300]
