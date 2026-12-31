"""Remove the demo data (every @demo.koresha account and everything that belongs to it).

Usage:
    python -m app.cleanup_demo           # dry run: shows what would be deleted, changes nothing
    python -m app.cleanup_demo --apply   # deletes it (asks for confirmation; add --yes to skip)

Real accounts are never touched. Repair categories are kept. Requests a real customer made with a
demo technician are removed too (the technician doesn't exist), and real technicians' ratings are
recalculated after demo reviews are removed. Everything runs in one transaction: all or nothing.
"""

from __future__ import annotations

import argparse
import sys
import uuid
from dataclasses import dataclass, field

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.orm import Session

from app.core.db import SessionLocal
from app.models import (
    ActivityEvent,
    Appointment,
    Conversation,
    Device,
    Dispute,
    EmailVerificationCode,
    JobOffer,
    JobPost,
    Message,
    Notification,
    Organization,
    OrganizationInvite,
    OrganizationMember,
    PasswordResetToken,
    Payment,
    Payout,
    PushToken,
    ReferralReward,
    RefreshToken,
    RepairRequest,
    Report,
    RequestPhoto,
    RequestUpdate,
    Review,
    SavedTechnician,
    TechnicianComment,
    TechnicianProfile,
    TechnicianService,
    User,
    UserSession,
    WorkSample,
)
from app.services.core import recalculate_rating
from app.services.email import UNDELIVERABLE_DOMAINS

DEMO_DOMAIN = UNDELIVERABLE_DOMAINS[0]  # "demo.koresha", as used by app.seed


@dataclass
class Plan:
    users: list[uuid.UUID] = field(default_factory=list)
    technicians: list[uuid.UUID] = field(default_factory=list)
    requests: list[uuid.UUID] = field(default_factory=list)
    conversations: list[uuid.UUID] = field(default_factory=list)
    real_technicians_reviewed: list[uuid.UUID] = field(default_factory=list)
    names: list[str] = field(default_factory=list)
    counts: dict[str, int] = field(default_factory=dict)


def _ids(db: Session, stmt) -> list[uuid.UUID]:
    return list(db.scalars(stmt).all())


def build_plan(db: Session) -> Plan:
    plan = Plan()
    plan.users = _ids(db, select(User.id).where(func.lower(User.email).like(f"%@{DEMO_DOMAIN}")))
    if not plan.users:
        return plan
    plan.technicians = _ids(db, select(TechnicianProfile.id).where(TechnicianProfile.user_id.in_(plan.users)))
    plan.names = sorted(
        {f"{first} {last}".strip() for first, last in db.execute(select(User.first_name, User.last_name).where(User.id.in_(plan.users)))}
    )
    plan.requests = _ids(
        db,
        select(RepairRequest.id).where(or_(RepairRequest.customer_id.in_(plan.users), RepairRequest.technician_id.in_(plan.technicians))),
    )
    plan.conversations = _ids(
        db,
        select(Conversation.id).where(
            or_(
                Conversation.customer_id.in_(plan.users),
                Conversation.technician_user_id.in_(plan.users),
                Conversation.request_id.in_(plan.requests),
            )
        ),
    )
    reviews = or_(
        Review.customer_id.in_(plan.users),
        Review.technician_id.in_(plan.technicians),
        Review.request_id.in_(plan.requests),
    )
    plan.real_technicians_reviewed = _ids(
        db, select(Review.technician_id).where(reviews, Review.technician_id.not_in(plan.technicians)).distinct()
    )

    def count(model, condition) -> int:
        return db.scalar(select(func.count()).select_from(model).where(condition)) or 0

    plan.counts = {
        "accounts": len(plan.users),
        "technician profiles": len(plan.technicians),
        "repair requests": len(plan.requests),
        "conversations": len(plan.conversations),
        "messages": count(Message, Message.conversation_id.in_(plan.conversations)),
        "appointments": count(Appointment, Appointment.request_id.in_(plan.requests)),
        "reviews": count(Review, reviews),
        "comments": count(
            TechnicianComment, or_(TechnicianComment.author_id.in_(plan.users), TechnicianComment.technician_id.in_(plan.technicians))
        ),
        "notifications": count(Notification, Notification.user_id.in_(plan.users)),
        "payouts": count(Payout, Payout.technician_id.in_(plan.technicians)),
        "services": count(TechnicianService, TechnicianService.technician_id.in_(plan.technicians)),
        "saved technicians": count(
            SavedTechnician,
            or_(SavedTechnician.customer_id.in_(plan.users), SavedTechnician.technician_id.in_(plan.technicians)),
        ),
        "reports": count(Report, Report.reporter_id.in_(plan.users)),
        "activity log entries": count(ActivityEvent, _demo_activity(plan)),
    }
    return plan


def _demo_activity(plan: Plan):
    """Log entries by a demo account, or unattributed seed entries that name a demo person."""
    mentions = [ActivityEvent.detail.contains(name) for name in plan.names if name]
    return (
        or_(ActivityEvent.actor_id.in_(plan.users), ActivityEvent.actor_id.is_(None) & or_(*mentions))
        if mentions
        else ActivityEvent.actor_id.in_(plan.users)
    )


def _delete_customer_extras(db: Session, users, techs) -> None:
    """Posted problems, saved devices and businesses of demo accounts."""
    posts = select(JobPost.id).where(JobPost.customer_id.in_(users))
    db.execute(delete(JobOffer).where(or_(JobOffer.post_id.in_(posts), JobOffer.technician_id.in_(techs))))
    db.execute(delete(JobPost).where(JobPost.customer_id.in_(users)))
    owned = list(
        db.scalars(
            select(OrganizationMember.organization_id).where(OrganizationMember.user_id.in_(users), OrganizationMember.role == "owner")
        )
    )
    for model in (RepairRequest, JobPost, Device):
        db.execute(update(model).where(model.organization_id.in_(owned)).values(organization_id=None))
    db.execute(delete(OrganizationInvite).where(OrganizationInvite.organization_id.in_(owned)))
    db.execute(delete(OrganizationMember).where(or_(OrganizationMember.user_id.in_(users), OrganizationMember.organization_id.in_(owned))))
    db.execute(delete(Organization).where(Organization.id.in_(owned)))
    devices = select(Device.id).where(Device.owner_id.in_(users))
    db.execute(update(RepairRequest).where(RepairRequest.device_id.in_(devices)).values(device_id=None))
    db.execute(update(JobPost).where(JobPost.device_id.in_(devices)).values(device_id=None))
    db.execute(delete(Device).where(Device.owner_id.in_(users)))


def apply_plan(db: Session, plan: Plan) -> None:
    """Delete in dependency order (explicitly, so it works whether or not the database cascades)."""
    if not plan.users:
        return
    users, techs, reqs, convs = plan.users, plan.technicians, plan.requests, plan.conversations

    db.execute(delete(Message).where(Message.conversation_id.in_(convs)))
    db.execute(delete(Conversation).where(Conversation.id.in_(convs)))
    db.execute(update(Report).where(Report.request_id.in_(reqs)).values(request_id=None))
    db.execute(delete(Report).where(Report.reporter_id.in_(users)))
    db.execute(delete(TechnicianComment).where(or_(TechnicianComment.author_id.in_(users), TechnicianComment.technician_id.in_(techs))))
    db.execute(delete(Review).where(or_(Review.customer_id.in_(users), Review.technician_id.in_(techs), Review.request_id.in_(reqs))))
    db.execute(delete(Appointment).where(Appointment.request_id.in_(reqs)))
    db.execute(delete(Payment).where(or_(Payment.request_id.in_(reqs), Payment.customer_id.in_(users))))
    db.execute(delete(Dispute).where(or_(Dispute.request_id.in_(reqs), Dispute.customer_id.in_(users))))
    db.execute(update(Dispute).where(Dispute.resolved_by_id.in_(users)).values(resolved_by_id=None))
    db.execute(delete(RequestUpdate).where(RequestUpdate.request_id.in_(reqs)))
    db.execute(delete(RequestPhoto).where(or_(RequestPhoto.request_id.in_(reqs), RequestPhoto.author_id.in_(users))))
    db.execute(delete(WorkSample).where(or_(WorkSample.request_id.in_(reqs), WorkSample.technician_id.in_(techs))))
    db.execute(delete(ReferralReward).where(or_(ReferralReward.referrer_id.in_(users), ReferralReward.referred_id.in_(users))))
    db.execute(update(ReferralReward).where(ReferralReward.request_id.in_(reqs)).values(request_id=None))
    db.execute(update(User).where(User.referred_by_id.in_(users)).values(referred_by_id=None))
    db.execute(delete(RepairRequest).where(RepairRequest.id.in_(reqs)))
    _delete_customer_extras(db, users, techs)
    db.execute(delete(SavedTechnician).where(or_(SavedTechnician.customer_id.in_(users), SavedTechnician.technician_id.in_(techs))))
    db.execute(delete(Payout).where(Payout.technician_id.in_(techs)))
    db.execute(delete(TechnicianService).where(TechnicianService.technician_id.in_(techs)))
    db.execute(delete(TechnicianProfile).where(TechnicianProfile.id.in_(techs)))
    db.execute(delete(Notification).where(Notification.user_id.in_(users)))
    db.execute(delete(ActivityEvent).where(_demo_activity(plan)))
    db.execute(delete(EmailVerificationCode).where(EmailVerificationCode.user_id.in_(users)))
    db.execute(delete(PasswordResetToken).where(PasswordResetToken.user_id.in_(users)))
    db.execute(delete(PushToken).where(PushToken.user_id.in_(users)))
    sessions = select(UserSession.id).where(UserSession.user_id.in_(users))
    db.execute(delete(RefreshToken).where(RefreshToken.session_id.in_(sessions)))
    db.execute(delete(UserSession).where(UserSession.user_id.in_(users)))
    # Rows written by demo users in records that stay (updates, appointments) lose their author link.
    db.execute(update(RequestUpdate).where(RequestUpdate.author_id.in_(users)).values(author_id=None))
    db.execute(update(Appointment).where(Appointment.created_by_id.in_(users)).values(created_by_id=None))
    db.execute(delete(User).where(User.id.in_(users)))

    # Real technicians who had demo reviews: recompute their rating from the reviews that remain.
    for tech in db.scalars(select(TechnicianProfile).where(TechnicianProfile.id.in_(plan.real_technicians_reviewed))):
        recalculate_rating(db, tech)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true", help="delete the demo data (default: dry run)")
    parser.add_argument("--yes", action="store_true", help="don't ask for confirmation")
    args = parser.parse_args()

    with SessionLocal() as db:
        plan = build_plan(db)
        if not plan.users:
            print(f"No @{DEMO_DOMAIN} accounts found. Nothing to do.")
            return
        kept = db.scalar(select(func.count()).select_from(User).where(User.id.not_in(plan.users))) or 0
        print(f"Demo data found (@{DEMO_DOMAIN}):")
        for label, value in plan.counts.items():
            print(f"  {label:<22} {value}")
        print(f"Real accounts kept: {kept}")
        if plan.real_technicians_reviewed:
            print(f"Ratings recalculated for {len(plan.real_technicians_reviewed)} real technician(s).")

        if not args.apply:
            print("\nDry run: nothing was changed. Run again with --apply to delete.")
            return
        if not args.yes:
            answer = input("\nType DELETE to permanently remove this demo data: ").strip()
            if answer != "DELETE":
                print("Cancelled. Nothing was changed.")
                sys.exit(1)
        apply_plan(db, plan)
        db.commit()
        print("Demo data removed.")


if __name__ == "__main__":
    main()
