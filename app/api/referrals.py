"""Invitations and the rewards they earn (rules in app.services.referrals)."""

from fastapi import APIRouter, HTTPException, status
from sqlalchemy import select

from app import schemas as s
from app.core.config import get_settings
from app.core.deps import DB, AdminUser, VerifiedUser, parse_uuid
from app.core.enums import ActivityTone, NotificationKind
from app.core.security import utcnow
from app.models import ReferralReward, RepairRequest, User
from app.services.core import dollars, log_activity, money_label, notify
from app.services.referrals import ensure_code

router = APIRouter(tags=["referrals"])

GUEST_STATUS = {"pending": "checking", "sent": "rewarded", "rejected": "not_rewarded"}


@router.get("/referrals", response_model=s.ReferralsOut)
def my_referrals(user: VerifiedUser, db: DB):
    guests = db.scalars(select(User).where(User.referred_by_id == user.id).order_by(User.created_at.desc()).limit(200)).all()
    rewards = {r.referred_id: r for r in db.scalars(select(ReferralReward).where(ReferralReward.referrer_id == user.id)).unique()}
    return s.ReferralsOut(
        code=user.referral_code or "",
        reward=float(get_settings().referral_reward_rwf),
        earned=dollars(sum(r.amount_cents for r in rewards.values() if r.status == "sent")),
        guests=[
            s.ReferralGuestOut(
                name=g.first_name, joined_at=g.created_at, status=GUEST_STATUS[rewards[g.id].status] if g.id in rewards else "joined"
            )
            for g in guests
        ],
    )


@router.post("/referrals/code", response_model=s.ReferralsOut)
def create_code(user: VerifiedUser, db: DB):
    """Create my invitation code (or keep the one I have)."""
    ensure_code(db, user)
    db.commit()
    return my_referrals(user, db)


def _reward_out(r: ReferralReward, code: str | None) -> s.ReferralRewardOut:
    return s.ReferralRewardOut(
        id=str(r.id),
        referrer_name=r.referrer.name,
        referrer_email=r.referrer.email,
        referrer_phone=r.referrer.phone,
        guest_name=r.referred.name,
        guest_role=r.referred.role,
        request_code=code,
        amount=dollars(r.amount_cents),
        status=r.status,
        reference=r.reference,
        created_at=r.created_at,
        processed_at=r.processed_at,
    )


@router.get("/admin/referral-rewards", response_model=list[s.ReferralRewardOut])
def rewards(_: AdminUser, db: DB):
    rows = db.scalars(select(ReferralReward).order_by(ReferralReward.created_at.desc()).limit(200)).unique().all()
    numbers = dict(
        db.execute(
            select(RepairRequest.id, RepairRequest.number).where(RepairRequest.id.in_([r.request_id for r in rows if r.request_id]))
        ).all()
    )
    return [_reward_out(r, f"REQ-{numbers[r.request_id]}" if r.request_id in numbers else None) for r in rows]


@router.post("/admin/referral-rewards/{reward_id}", response_model=s.ReferralRewardOut)
def decide(reward_id: str, data: s.ReferralDecisionIn, admin: AdminUser, db: DB):
    reward = (
        db.scalars(select(ReferralReward).where(ReferralReward.id == parse_uuid(reward_id, "Reward")).with_for_update(of=ReferralReward))
        .unique()
        .one_or_none()
    )
    if reward is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Reward not found")
    if reward.status != "pending":
        raise HTTPException(status.HTTP_409_CONFLICT, "This reward was already decided")
    reference = data.reference.strip()
    if len(reference) < 3:
        need = "Enter the Mobile Money reference of the transfer" if data.status == "sent" else "Say why the reward is refused"
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, need)
    reward.status, reward.reference, reward.processed_at = data.status, reference, utcnow()
    amount = money_label(reward.amount_cents)
    sent = data.status == "sent"
    notify(
        db,
        reward.referrer_id,
        NotificationKind.PAYOUT,
        f"Your reward of {amount} was sent" if sent else "Your invitation reward was refused",
        f"For inviting {reward.referred.first_name}. {'Reference' if sent else 'Reason'}: {reference}.",
    )
    log_activity(
        db,
        f"referral.{data.status}",
        "Referral reward sent" if sent else "Referral reward refused",
        f"{amount} for {reward.referrer.name}: {reference}.",
        ActivityTone.GREEN if sent else ActivityTone.RED,
        admin.id,
    )
    db.commit()
    db.refresh(reward)
    return _reward_out(reward, None)
