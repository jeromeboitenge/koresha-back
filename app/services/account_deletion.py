"""Delete an account at the person's request (app stores and Rwanda's data protection law require it).

Personal data is erased: name, email, phone, city, photo, password, preferences, notifications,
saved technicians, codes, sessions, push tokens and the photos they attached to repairs. The user row itself is kept, renamed
"Deleted user", so the other side of past repairs, conversations and reviews still makes sense.
Open repairs are cancelled and the other side is told. A technician's profile leaves the marketplace.
"""

from __future__ import annotations

import secrets

from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session

from app.core.enums import AccountStatus, NotificationKind, RequestStatus, UserRole
from app.core.security import hash_password, utcnow
from app.models import (
    Device,
    EmailVerificationCode,
    JobOffer,
    JobPost,
    Notification,
    OrganizationInvite,
    OrganizationMember,
    PasswordResetToken,
    PushToken,
    ReferralReward,
    RepairRequest,
    RequestPhoto,
    Review,
    SavedTechnician,
    TechnicianComment,
    TechnicianProfile,
    User,
    UserSession,
    WorkSample,
)
from app.services.businesses import OWNER
from app.services.core import notify
from app.services.settlement import close_request
from app.services.two_factor import turn_off

DELETED_DOMAIN = "deleted.koresha"
OPEN_STATUSES = (RequestStatus.PENDING, RequestStatus.ACCEPTED, RequestStatus.IN_PROGRESS)


class CannotDelete(Exception):
    pass


def delete_account(db: Session, user: User) -> None:
    if user.role == UserRole.ADMIN:
        raise CannotDelete("Administrator accounts can't be deleted from the app. Ask another administrator.")
    member = db.get(OrganizationMember, user.id)
    if member is not None and member.role == OWNER:
        raise CannotDelete("Close your business account first (Dashboard, Business), then delete your account.")
    now = utcnow()
    name = user.name
    tech = db.scalar(select(TechnicianProfile).where(TechnicianProfile.user_id == user.id))

    # Open repairs end now; the other side is told.
    open_requests = select(RepairRequest).where(RepairRequest.status.in_(OPEN_STATUSES))
    as_customer = db.scalars(open_requests.where(RepairRequest.customer_id == user.id)).all()
    as_technician = db.scalars(open_requests.where(RepairRequest.technician_id == tech.id)).all() if tech else []
    for req in [*as_customer, *as_technician]:
        req.status = RequestStatus.CANCELLED
        req.cancelled_at = now
        close_request(db, req)
        other = req.technician.user_id if req.customer_id == user.id else req.customer_id
        notify(
            db,
            other,
            NotificationKind.REQUEST,
            f"Repair {req.code} was cancelled",
            f"{name} closed their Koresha account, so this {req.device} repair was cancelled.",
        )

    if member is not None:  # devices they registered for the business stay with its owner
        owner = select(OrganizationMember.user_id).where(
            OrganizationMember.organization_id == member.organization_id, OrganizationMember.role == OWNER
        )
        db.execute(
            update(Device)
            .where(Device.owner_id == user.id, Device.organization_id == member.organization_id)
            .values(owner_id=owner.scalar_subquery())
        )
    # Posted problems, saved devices and invitations are only theirs, so they go completely.
    posts = select(JobPost.id).where(JobPost.customer_id == user.id)
    devices = select(Device.id).where(Device.owner_id == user.id)
    db.execute(update(RepairRequest).where(RepairRequest.post_id.in_(posts)).values(post_id=None))
    db.execute(update(RepairRequest).where(RepairRequest.device_id.in_(devices)).values(device_id=None))
    db.execute(update(JobPost).where(JobPost.device_id.in_(devices)).values(device_id=None))
    db.execute(delete(JobOffer).where(JobOffer.post_id.in_(posts)))
    db.execute(delete(JobPost).where(JobPost.customer_id == user.id))
    db.execute(delete(Device).where(Device.owner_id == user.id))
    db.execute(delete(OrganizationMember).where(OrganizationMember.user_id == user.id))
    db.execute(delete(OrganizationInvite).where(OrganizationInvite.email == user.email))
    db.execute(update(User).where(User.referred_by_id == user.id).values(referred_by_id=None))
    db.execute(
        update(ReferralReward)
        .where(ReferralReward.referrer_id == user.id, ReferralReward.status == "pending")
        .values(status="rejected", reference="Account deleted", processed_at=now)
    )
    # Photos of their devices leave the technicians' public profiles.
    own_repairs = select(RepairRequest.id).where(RepairRequest.customer_id == user.id)
    db.execute(delete(WorkSample).where(WorkSample.request_id.in_(own_repairs)))
    if tech:
        db.execute(delete(WorkSample).where(WorkSample.technician_id == tech.id))
        db.execute(delete(JobOffer).where(JobOffer.technician_id == tech.id, JobOffer.status != "chosen"))

    # Contact details they gave on their own requests.
    db.execute(
        update(RepairRequest).where(RepairRequest.customer_id == user.id).values(contact_name="Deleted user", contact="", location="")
    )
    for model, column in (
        (Notification, Notification.user_id),
        (SavedTechnician, SavedTechnician.customer_id),
        (TechnicianComment, TechnicianComment.author_id),
        (EmailVerificationCode, EmailVerificationCode.user_id),
        (PasswordResetToken, PasswordResetToken.user_id),
        (PushToken, PushToken.user_id),
        (RequestPhoto, RequestPhoto.author_id),
    ):
        db.execute(delete(model).where(column == user.id))
    # Photos they added to their reviews (the review text stays, as "Deleted user").
    db.execute(update(Review).where(Review.customer_id == user.id).values(photos=[]))
    if tech:
        db.execute(delete(SavedTechnician).where(SavedTechnician.technician_id == tech.id))
        tech.bio = ""
        tech.business_name = None
        tech.verification_documents = []
        tech.latitude = None
        tech.longitude = None
        tech.payout_method = None  # a mobile-money number is personal data
        tech.payout_method_changed_at = None
    db.execute(update(UserSession).where(UserSession.user_id == user.id, UserSession.revoked_at.is_(None)).values(revoked_at=now))

    user.email = f"deleted-{user.id.hex}@{DELETED_DOMAIN}"
    user.first_name, user.last_name = "Deleted", "user"
    user.phone = user.city = user.avatar_url = user.status_reason = None
    user.password_hash = hash_password(secrets.token_urlsafe(32))  # nobody knows it
    user.preferences = {}
    turn_off(user)
    user.referral_code = None
    user.email_verified_at = None
    user.status = AccountStatus.SUSPENDED  # can't sign in; hidden from the marketplace
    user.deleted_at = now
