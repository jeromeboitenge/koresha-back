"""Invitations. Someone who invites a customer or a technician earns a reward when that person's first
repair is confirmed. Nothing is paid automatically: an administrator checks each reward and sends it,
because two accounts of the same person could otherwise create money. REFERRAL_REWARD_RWF = 0 turns
rewards off; invitations are still counted."""

from __future__ import annotations

import secrets

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.enums import NotificationKind
from app.models import ReferralReward, RepairRequest, User
from app.services.core import money_label, notify, notify_admins

_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"  # no look-alikes


def ensure_code(db: Session, user: User) -> str:
    """The person's invitation code, created on first use (no commit)."""
    while user.referral_code is None:
        code = "".join(secrets.choice(_ALPHABET) for _ in range(8))
        if db.scalar(select(User.id).where(User.referral_code == code)) is None:
            user.referral_code = code
    return user.referral_code


def referrer_of(db: Session, code: str | None) -> User | None:
    """Unknown codes are ignored: a mistyped invitation must not stop someone from signing up."""
    if not code or not code.strip():
        return None
    user = db.scalar(select(User).where(User.referral_code == code.strip().upper()))
    return user if user is not None and user.deleted_at is None else None


def reward_first_repair(db: Session, req: RepairRequest) -> None:
    """A repair was confirmed: create the rewards it earns (no commit)."""
    amount = get_settings().referral_reward_rwf * 100
    if amount <= 0:
        return
    people = (req.customer, req.technician.user)
    for guest, other in (people, people[::-1]):
        # Someone hiring the person they invited proves nothing.
        if guest.referred_by_id is None or guest.referred_by_id == other.id:
            continue
        if db.scalar(select(ReferralReward.id).where(ReferralReward.referred_id == guest.id)):
            continue
        referrer = db.get(User, guest.referred_by_id)
        if referrer is None or referrer.deleted_at is not None:
            continue
        db.add(ReferralReward(referrer_id=referrer.id, referred_id=guest.id, request_id=req.id, amount_cents=amount))
        notify(
            db,
            referrer.id,
            NotificationKind.PAYOUT,
            f"You earned {money_label(amount)}",
            f"{guest.first_name}, whom you invited, finished a first repair. Koresha checks the reward, then sends it.",
        )
        notify_admins(
            db,
            NotificationKind.PAYOUT,
            "Referral reward to check",
            f"{money_label(amount)} for {referrer.name}, who invited {guest.name} ({req.code}).",
            "/admin/dashboard?section=referrals",
        )
