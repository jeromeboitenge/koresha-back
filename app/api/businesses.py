"""Business accounts: staff, shared devices and one monthly statement of the finished repairs."""

import re
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta, timezone

from fastapi import APIRouter, HTTPException, Request, status
from sqlalchemy import func, select, update

from app import schemas as s
from app.core.deps import DB, CustomerUser, VerifiedCustomer, parse_uuid
from app.core.enums import ActivityTone, DisputeOutcome, NotificationKind, PaymentStatus, RequestStatus
from app.core.ratelimit import limiter
from app.core.security import aware
from app.models import Device, Dispute, JobPost, Organization, OrganizationInvite, OrganizationMember, Payment, RepairRequest, User
from app.services import currency
from app.services.businesses import OWNER, STAFF, membership
from app.services.core import dollars, log_activity, notify, with_unique_number

router = APIRouter(prefix="/business", tags=["business accounts"])

KIGALI = timezone(timedelta(hours=2))
MAX_PEOPLE = 100
LINK = "/customer/dashboard?section=business"
OPEN = (RequestStatus.PENDING, RequestStatus.ACCEPTED, RequestStatus.IN_PROGRESS)


def _invite_out(invite: OrganizationInvite) -> s.BusinessInviteOut:
    return s.BusinessInviteOut(id=str(invite.id), business_name=invite.organization.name, email=invite.email, created_at=invite.created_at)


def _page(db: DB, user: User) -> s.BusinessPageOut:
    received: Sequence[OrganizationInvite] = []
    if user.email_verified:  # an unconfirmed address could belong to someone else
        received = db.scalars(select(OrganizationInvite).where(OrganizationInvite.email == user.email)).unique().all()
    member = membership(db, user)
    if member is None:
        return s.BusinessPageOut(received=[_invite_out(i) for i in received])
    org = db.get_one(Organization, member.organization_id)
    owner = member.role == OWNER
    invites: Sequence[OrganizationInvite] = []
    if owner:
        invites = db.scalars(select(OrganizationInvite).where(OrganizationInvite.organization_id == org.id)).unique().all()
    return s.BusinessPageOut(
        business=s.BusinessOut(
            id=str(org.id),
            name=org.name,
            tin=org.tin,
            address=org.address,
            role=member.role,
            members=[
                s.BusinessMemberOut(user_id=str(m.user_id), name=m.user.name, email=m.user.email, role=m.role, joined_at=m.created_at)
                for m in org.members
            ]
            if owner
            else [],
            invites=[_invite_out(i) for i in invites],
        ),
        received=[_invite_out(i) for i in received],
    )


def _owned(db: DB, user: User) -> Organization:
    member = membership(db, user)
    if member is None or member.role != OWNER:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only the owner of the business account can do this")
    return db.get_one(Organization, member.organization_id)


@router.get("", response_model=s.BusinessPageOut)
def my_business(user: CustomerUser, db: DB):
    return _page(db, user)


@router.post("", response_model=s.BusinessPageOut, status_code=status.HTTP_201_CREATED)
def create_business(data: s.BusinessIn, user: VerifiedCustomer, db: DB):
    if membership(db, user) is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, "You already belong to a business account")
    org = with_unique_number(db, Organization, lambda n: Organization(number=n, name=data.name, tin=data.tin, address=data.address.strip()))
    db.add(OrganizationMember(user_id=user.id, organization_id=org.id, role=OWNER))
    log_activity(db, "business.created", "New business account", f"{org.name}, opened by {user.name}.", ActivityTone.BRAND, user.id)
    db.commit()
    db.expire_all()
    return _page(db, user)


@router.patch("", response_model=s.BusinessPageOut)
def update_business(data: s.BusinessIn, user: VerifiedCustomer, db: DB):
    org = _owned(db, user)
    org.name, org.tin, org.address = data.name, data.tin, data.address.strip()
    db.commit()
    return _page(db, user)


@router.delete("", response_model=s.Ok)
def close_business(user: VerifiedCustomer, db: DB):
    """Everyone keeps their own account and repairs; only the shared part goes away."""
    org = _owned(db, user)
    for model in (RepairRequest, JobPost, Device):
        db.execute(update(model).where(model.organization_id == org.id).values(organization_id=None))
    for member in org.members:
        if member.user_id != user.id:
            notify(db, member.user_id, NotificationKind.SYSTEM, f"{org.name} closed its business account", "Your own account stays open.")
    for invite in db.scalars(select(OrganizationInvite).where(OrganizationInvite.organization_id == org.id)).unique():
        db.delete(invite)
    db.flush()
    db.delete(org)
    db.commit()
    return s.Ok(message="Business account closed")


@router.post("/invites", response_model=s.BusinessPageOut, status_code=status.HTTP_201_CREATED)
@limiter.limit("60/hour")
def invite(request: Request, data: s.BusinessInviteIn, user: VerifiedCustomer, db: DB):
    """Invite someone by email. The answer never says whether that address has an account."""
    org = _owned(db, user)
    if any(m.user.email == data.email for m in org.members):
        raise HTTPException(status.HTTP_409_CONFLICT, "This person is already in your business account")
    waiting = select(OrganizationInvite).where(OrganizationInvite.organization_id == org.id)
    if db.scalar(waiting.where(OrganizationInvite.email == data.email)) is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, "You already invited this address")
    invited = db.scalar(select(func.count(OrganizationInvite.id)).where(OrganizationInvite.organization_id == org.id)) or 0
    if len(org.members) + invited >= MAX_PEOPLE:
        raise HTTPException(status.HTTP_409_CONFLICT, f"A business account can have up to {MAX_PEOPLE} people")
    db.add(OrganizationInvite(organization_id=org.id, email=data.email))
    person = db.scalar(select(User).where(User.email == data.email))
    if person is not None:
        notify(db, person.id, NotificationKind.SYSTEM, f"{org.name} invited you", f"{user.name} wants to add you to their business.", LINK)
    db.commit()
    return _page(db, user)


@router.delete("/invites/{invite_id}", response_model=s.BusinessPageOut)
def cancel_invite(invite_id: str, user: VerifiedCustomer, db: DB):
    """The owner takes an invitation back, or the invited person declines it."""
    found = db.get(OrganizationInvite, parse_uuid(invite_id, "Invitation"))
    member = membership(db, user)
    owner = found is not None and member is not None and member.role == OWNER and member.organization_id == found.organization_id
    if found is None or not (owner or found.email == user.email):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Invitation not found")
    db.delete(found)
    db.commit()
    return _page(db, user)


@router.post("/invites/{invite_id}/accept", response_model=s.BusinessPageOut)
def accept_invite(invite_id: str, user: VerifiedCustomer, db: DB):
    found = db.get(OrganizationInvite, parse_uuid(invite_id, "Invitation"))
    if found is None or found.email != user.email:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Invitation not found")
    if membership(db, user) is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, "Leave your current business account first")
    org = found.organization
    db.add(OrganizationMember(user_id=user.id, organization_id=org.id, role=STAFF))
    for member in org.members:
        if member.role == OWNER:
            notify(
                db, member.user_id, NotificationKind.SYSTEM, f"{user.name} joined {org.name}", "They can now order repairs for it.", LINK
            )
    db.delete(found)
    db.commit()
    db.expire_all()
    return _page(db, user)


@router.delete("/members/{user_id}", response_model=s.BusinessPageOut)
def remove_member(user_id: str, user: VerifiedCustomer, db: DB):
    """The owner removes someone, or a member leaves. Past business repairs stay on the statements."""
    target = db.get(OrganizationMember, parse_uuid(user_id, "Person"))
    me = membership(db, user)
    if target is None or me is None or target.organization_id != me.organization_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Person not found")
    if target.user_id != user.id and me.role != OWNER:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only the owner of the business account can do this")
    if target.role == OWNER:
        raise HTTPException(status.HTTP_409_CONFLICT, "The owner can't leave. Close the business account instead.")
    org = db.get_one(Organization, me.organization_id)
    # Business devices they registered stay with the business.
    db.execute(update(Device).where(Device.owner_id == target.user_id, Device.organization_id == org.id).values(owner_id=_owner_id(org)))
    if target.user_id != user.id:
        notify(db, target.user_id, NotificationKind.SYSTEM, f"You left {org.name}", "Its owner removed you. Your own account stays open.")
    db.delete(target)
    db.commit()
    db.expire_all()
    return _page(db, user)


def _owner_id(org: Organization):
    return next(m.user_id for m in org.members if m.role == OWNER)


@router.get("/statements/{month}", response_model=s.BusinessStatementOut)
def statement(month: str, user: CustomerUser, db: DB):
    """The repairs finished in one month (Rwanda time), e.g. /business/statements/2027-01. Refunded ones are left out."""
    if not re.fullmatch(r"20\d\d-(0[1-9]|1[0-2])", month):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Choose a month, for example 2027-01")
    org = _owned(db, user)
    year, number = (int(part) for part in month.split("-"))
    start = datetime(year, number, 1, tzinfo=KIGALI)
    end = datetime(year + number // 12, number % 12 + 1, 1, tzinfo=KIGALI)
    ours = select(RepairRequest).where(RepairRequest.organization_id == org.id)
    done = list(
        db.scalars(
            ours.where(
                RepairRequest.status == RequestStatus.COMPLETED,
                RepairRequest.completed_at >= start.astimezone(UTC),
                RepairRequest.completed_at < end.astimezone(UTC),
            ).order_by(RepairRequest.completed_at)
        ).unique()
    )
    ids = [r.id for r in done]
    refunded = set(db.scalars(select(Dispute.request_id).where(Dispute.request_id.in_(ids), Dispute.outcome == DisputeOutcome.REFUND)))
    paid = set(db.scalars(select(Payment.request_id).where(Payment.request_id.in_(ids), Payment.status == PaymentStatus.SUCCEEDED)))
    done = [r for r in done if r.id not in refunded]
    return s.BusinessStatementOut(
        number=f"ST-{org.number}-{month.replace('-', '')}",
        month=month,
        business_name=org.name,
        tin=org.tin,
        address=org.address,
        currency=currency.CURRENCY,
        lines=[
            s.StatementLine(
                request_id=str(r.id),
                code=r.code,
                receipt_number=r.receipt_number,
                completed_at=aware(r.completed_at),
                device=r.device,
                service=r.service_name,
                technician_name=r.technician.user.name,
                requested_by=r.customer.name,
                amount=dollars(r.estimate_cents),
                paid_online=r.id in paid,
            )
            for r in done
        ],
        total=dollars(sum(r.estimate_cents for r in done)),
        open_repairs=db.scalar(
            select(func.count(RepairRequest.id)).where(RepairRequest.organization_id == org.id, RepairRequest.status.in_(OPEN))
        )
        or 0,
    )
