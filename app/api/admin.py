from datetime import timedelta
from typing import Literal

from fastapi import APIRouter, HTTPException, Query, Request, status
from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.orm import selectinload

from app import schemas as s
from app.cleanup_demo import DEMO_DOMAIN, Plan, apply_plan, build_plan
from app.core.config import get_settings
from app.core.deps import DB, AdminUser, parse_uuid
from app.core.enums import (
    AccountStatus,
    ActivityTone,
    DisputeStatus,
    NotificationKind,
    PayoutStatus,
    ReportStatus,
    RequestStatus,
    ReviewStatus,
    UserRole,
    VerificationStatus,
)
from app.core.ratelimit import client_ip
from app.core.security import aware, create_access_token, hash_password, utcnow
from app.models import (
    ActivityEvent,
    Dispute,
    Payout,
    RepairRequest,
    Report,
    Review,
    ServiceCategory,
    TechnicianComment,
    TechnicianProfile,
    User,
    UserSession,
)
from app.services import two_factor
from app.services.accounts import (
    DEFAULT_PREFERENCES,
    SUPPORT_VIEW_AGENT,
    check_categories,
    create_technician_profile,
    split_name,
    temporary_password,
)
from app.services.core import dollars, log_activity, money_label, notify, recalculate_rating, user_out
from app.services.samples import add_sample_technicians

router = APIRouter(prefix="/admin", tags=["administration"])


def _month_start(dt, back: int = 0):
    year, month = dt.year, dt.month - back
    while month <= 0:
        month += 12
        year -= 1
    return dt.replace(year=year, month=month, day=1, hour=0, minute=0, second=0, microsecond=0)


@router.get("/stats", response_model=s.AdminStatsOut)
def stats(_: AdminUser, db: DB):
    now = utcnow()
    month = _month_start(now)
    count = lambda stmt: db.scalar(stmt) or 0  # noqa: E731

    customers = count(select(func.count(User.id)).where(User.role == UserRole.CUSTOMER))
    new_customers = count(select(func.count(User.id)).where(User.role == UserRole.CUSTOMER, User.created_at >= month))
    techs = db.execute(
        select(TechnicianProfile.verification_status, TechnicianProfile.renewal_requested_at, User.status, User.city).join(
            User, User.id == TechnicianProfile.user_id
        )
    ).all()
    verified = [t for t in techs if t.verification_status == VerificationStatus.VERIFIED and t.status == AccountStatus.ACTIVE]
    pending = [t for t in techs if t.verification_status == VerificationStatus.PENDING or t.renewal_requested_at is not None]

    # Added up by the database, so this stays fast however many repairs there are.
    by_status = {
        state: (n, amount or 0)
        for state, n, amount in db.execute(
            select(RepairRequest.status, func.count(), func.sum(RepairRequest.estimate_cents)).group_by(RepairRequest.status)
        )
    }
    total = sum(n for n, _ in by_status.values())
    completed, gross = by_status.get(RequestStatus.COMPLETED, (0, 0))
    closed = completed + sum(by_status.get(state, (0, 0))[0] for state in (RequestStatus.CANCELLED, RequestStatus.DECLINED))

    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    day = timedelta(days=1)
    days = [today - i * day for i in range(6, -1, -1)]
    months = [(_month_start(now, back), _month_start(now, back - 1) if back else now + day) for back in range(5, -1, -1)]

    def created(start, end):
        return and_(RepairRequest.created_at >= start, RepairRequest.created_at < end)

    is_completed = RepairRequest.status == RequestStatus.COMPLETED
    figures = list(
        db.execute(
            select(
                *(func.count().filter(created(start, start + day)) for start in days),
                func.count().filter(created(today - 13 * day, today - 6 * day)),
                *(func.count().filter(created(start, end)) for start, end in months),
                *(func.sum(RepairRequest.estimate_cents).filter(created(start, end), is_completed) for start, end in months),
            )
            .select_from(RepairRequest)
            .where(RepairRequest.created_at >= min(months[0][0], today - 13 * day))
        ).one()
    )
    per_day, previous_week, per_month, revenue = figures[:7], figures[7], figures[8:14], figures[14:]
    weekly = [s.SeriesPoint(label=start.strftime("%a"), value=n) for start, n in zip(days, per_day, strict=True)]
    this_week = sum(per_day)
    change = ((this_week - previous_week) / previous_week * 100) if previous_week else 0.0
    monthly = [
        s.SeriesPoint(label=start.strftime("%b"), value=n, secondary=dollars(amount or 0))
        for (start, _), n, amount in zip(months, per_month, revenue, strict=True)
    ]

    names = dict(db.execute(select(ServiceCategory.slug, ServiceCategory.short_name)).all())
    by_cat = dict(db.execute(select(RepairRequest.category_slug, func.count()).group_by(RepairRequest.category_slug)).all())
    distribution = [
        s.CategoryShare(category=k, label=names.get(k, k), requests=v) for k, v in sorted(by_cat.items(), key=lambda kv: (-kv[1], kv[0]))
    ]

    open_moderation = (
        count(select(func.count(Review.id)).where(Review.status == ReviewStatus.FLAGGED))
        + count(select(func.count(TechnicianComment.id)).where(TechnicianComment.status == ReviewStatus.FLAGGED))
        + count(select(func.count(Report.id)).where(Report.status == ReportStatus.OPEN))
    )
    listed = [t for t in techs if t.status == AccountStatus.ACTIVE and t.verification_status != VerificationStatus.REJECTED]
    return s.AdminStatsOut(
        total_customers=customers,
        customers_this_month=new_customers,
        active_technicians=len(verified),
        technician_cities=len({t.city for t in verified if t.city}),
        total_requests=total,
        requests_this_month=per_month[-1],
        completed_requests=completed,
        completion_rate=round(completed / closed * 100, 1) if closed else 0.0,
        pending_verifications=len(pending),
        verified_technicians=len(verified),
        verified_share=round(len(verified) / len(listed) * 100, 1) if listed else 0.0,
        open_moderation=open_moderation,
        open_disputes=count(select(func.count(Dispute.id)).where(Dispute.status == DisputeStatus.OPEN)),
        pending_payouts=count(select(func.count(Payout.id)).where(Payout.status == PayoutStatus.PENDING)),
        gross_volume=dollars(gross),
        weekly_volume=weekly,
        weekly_change=round(change, 1),
        monthly_growth=monthly,
        category_distribution=distribution,
    )


@router.get("/users", response_model=s.Page[s.AdminUserOut])
def list_users(
    _: AdminUser,
    db: DB,
    q: str | None = Query(default=None, max_length=120),
    role: UserRole | None = None,
    status_filter: AccountStatus | None = Query(default=None, alias="status"),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
):
    stmt = select(User).where(User.deleted_at.is_(None))  # deleted accounts are gone for admins too
    if q and q.strip():
        like = f"%{q.strip().lower()}%"
        stmt = stmt.where(
            or_(
                func.lower(User.first_name + " " + User.last_name).like(like),
                func.lower(User.email).like(like),
                func.lower(func.coalesce(User.city, "")).like(like),
            )
        )
    if role:
        stmt = stmt.where(User.role == role)
    if status_filter:
        stmt = stmt.where(User.status == status_filter)
    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    users = (
        db.scalars(stmt.options(selectinload(User.technician)).order_by(User.created_at.desc()).limit(limit).offset(offset)).unique().all()
    )

    ids = [u.id for u in users]
    customer_counts = dict(
        db.execute(
            select(RepairRequest.customer_id, func.count()).where(RepairRequest.customer_id.in_(ids)).group_by(RepairRequest.customer_id)
        ).all()
    )
    items = [_admin_user_out(u, customer_counts.get(u.id, 0)) for u in users]
    return s.Page(items=items, total=total, limit=limit, offset=offset)


def _admin_user_out(u: User, customer_requests: int = 0) -> s.AdminUserOut:
    tech = u.technician
    if u.role == UserRole.TECHNICIAN and tech:
        verification, n = tech.verification_status, tech.completed_jobs
    else:
        verification, n = VerificationStatus.VERIFIED, customer_requests
    return s.AdminUserOut(
        id=str(u.id),
        name=u.name,
        initials=u.initials,
        email=u.email,
        role=u.role,
        location=u.city or "—",
        joined=u.created_at,
        verification=verification,
        status=u.status,
        requests=n,
        technician_slug=tech.slug if tech else None,
    )


def _other_user(db: DB, admin: User, user_id: str, action: str) -> User:
    """A user an administrator acts on: not themselves, not a deleted account, not another administrator."""
    user = db.get(User, parse_uuid(user_id, "User"))
    if user is None or user.deleted_at is not None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "User not found")
    if user.id == admin.id:
        raise HTTPException(status.HTTP_409_CONFLICT, f"You cannot {action} your own account")
    if user.role == UserRole.ADMIN:
        raise HTTPException(status.HTTP_403_FORBIDDEN, f"You cannot {action} another administrator's account")
    return user


@router.post("/users", response_model=s.TemporaryPasswordOut, status_code=status.HTTP_201_CREATED)
def create_user(data: s.AdminCreateUserIn, admin: AdminUser, db: DB):
    """Add a customer, technician or administrator. They sign in with the temporary password shown once."""
    if db.scalar(select(User.id).where(func.lower(User.email) == data.email.lower())):
        raise HTTPException(status.HTTP_409_CONFLICT, "An account with this email already exists")
    is_tech = data.role == UserRole.TECHNICIAN
    if is_tech:
        if not (data.city and data.phone and data.specialties):
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Technicians need a city, a phone number and at least one specialty")
        check_categories(db, data.specialties)
    password = temporary_password()
    first, last = split_name(data.full_name)
    user = User(
        email=data.email,
        password_hash=hash_password(password),
        first_name=first,
        last_name=last,
        phone=data.phone,
        city=data.city,
        role=data.role,
        # The administrator vouches for the address; there is no code to confirm.
        email_verified_at=utcnow(),
        preferences=dict(DEFAULT_PREFERENCES),
    )
    db.add(user)
    db.flush()
    if is_tech:
        create_technician_profile(db, user, data.full_name, data.specialties, data.experience_years or 0, None)
    log_activity(
        db,
        "user.created",
        "Account created",
        f"{admin.name} added {user.name} ({user.email}) as {data.role.value}.",
        ActivityTone.AMBER if data.role == UserRole.ADMIN else ActivityTone.BRAND,
        admin.id,
    )
    db.commit()
    db.refresh(user)
    return s.TemporaryPasswordOut(user=_admin_user_out(user), temporary_password=password)


@router.post("/users/{user_id}/password", response_model=s.TemporaryPasswordOut)
def reset_user_password(user_id: str, admin: AdminUser, db: DB):
    """Give someone a new temporary password (e.g. they lost access to their email) and sign them out everywhere."""
    user = _other_user(db, admin, user_id, "reset the password of")
    password = temporary_password()
    user.password_hash = hash_password(password)
    db.execute(update(UserSession).where(UserSession.user_id == user.id, UserSession.revoked_at.is_(None)).values(revoked_at=utcnow()))
    log_activity(
        db, "user.password_reset", "Password reset by support", f"{admin.name} reset {user.name}'s password.", ActivityTone.AMBER, admin.id
    )
    db.commit()
    return s.TemporaryPasswordOut(user=_admin_user_out(user), temporary_password=password)


@router.post("/users/{user_id}/two-factor/off", response_model=s.Ok)
def turn_off_two_factor(user_id: str, admin: AdminUser, db: DB):
    """Someone lost both their phone and their recovery codes. Check who they are before using this."""
    user = _other_user(db, admin, user_id, "turn off two-factor sign-in for")
    if user.two_factor_enabled_at is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "Two-factor sign-in is not on for this account")
    two_factor.turn_off(user)
    db.execute(update(UserSession).where(UserSession.user_id == user.id, UserSession.revoked_at.is_(None)).values(revoked_at=utcnow()))
    notify(
        db,
        user.id,
        NotificationKind.SYSTEM,
        "Two-factor sign-in was turned off by support",
        "If you didn't ask for this, change your password and contact Koresha right away.",
        email=True,
    )
    log_activity(
        db,
        "user.two_factor_off",
        "Two-factor sign-in turned off",
        f"{admin.name} turned it off for {user.name}.",
        ActivityTone.AMBER,
        admin.id,
    )
    db.commit()
    return s.Ok(message="Two-factor sign-in is off. They have been signed out everywhere.")


@router.post("/users/{user_id}/support-view", response_model=s.SupportViewOut)
def start_support_view(user_id: str, request: Request, admin: AdminUser, db: DB):
    """See the app exactly as this person does, read-only, for a short time. Logged, and listed in their devices."""
    user = _other_user(db, admin, user_id, "open a support view of")
    minutes = get_settings().support_view_minutes
    session = UserSession(
        user_id=user.id,
        user_agent=f"{SUPPORT_VIEW_AGENT} · {admin.name}"[:500],
        ip_address=client_ip(request),
        expires_at=utcnow() + timedelta(minutes=minutes),
    )
    db.add(session)
    db.flush()
    log_activity(
        db,
        "support.view",
        "Support view opened",
        f"{admin.name} opened {user.name}'s account in read-only support view.",
        ActivityTone.AMBER,
        admin.id,
    )
    db.commit()
    return s.SupportViewOut(
        user=user_out(user),
        access_token=create_access_token(user.id, user.role.value, session.id, actor_id=admin.id, minutes=minutes),
        expires_in=minutes * 60,
    )


@router.patch("/users/{user_id}/status", response_model=s.Ok)
def set_user_status(user_id: str, data: s.AccountStatusIn, admin: AdminUser, db: DB):
    user = db.get(User, parse_uuid(user_id, "User"))
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "User not found")
    if user.id == admin.id:
        raise HTTPException(status.HTTP_409_CONFLICT, "You cannot change your own account status")
    if user.role == UserRole.ADMIN:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Administrator accounts cannot be suspended here")
    user.status = data.status
    user.status_reason = data.reason
    if data.status == AccountStatus.SUSPENDED:
        db.execute(update(UserSession).where(UserSession.user_id == user.id, UserSession.revoked_at.is_(None)).values(revoked_at=utcnow()))
    verb = "suspended" if data.status == AccountStatus.SUSPENDED else "reactivated"
    log_activity(
        db,
        f"user.{verb}",
        f"Account {verb}",
        f"{admin.name} {verb} {user.name}: {data.reason}",
        ActivityTone.RED if verb == "suspended" else ActivityTone.GREEN,
        admin.id,
    )
    db.commit()
    return s.Ok(message=f"{user.name} {verb}")


def _verification_out(t: TechnicianProfile) -> s.VerificationOut:
    return s.VerificationOut(
        id=str(t.id),
        user_id=str(t.user_id),
        technician_slug=t.slug,
        name=t.user.name,
        initials=t.user.initials,
        email=t.user.email,
        avatar=t.user.avatar_url,
        location=t.user.city or "—",
        specialty=t.specialization or ", ".join(t.category_slugs or []),
        experience_years=t.years_experience,
        submitted_at=t.verification_submitted_at,
        documents=list(t.verification_documents or []),
        note=t.verification_note,
        checks=list(t.verification_checks or []),
        status=t.verification_status,
        phone=t.user.phone,
        email_verified=t.user.email_verified,
        has_photo=bool(t.user.avatar_url),
        latitude=t.latitude,
        longitude=t.longitude,
        location_accuracy_m=t.location_accuracy_m,
        onboarding_complete=t.onboarding_complete,
        expires_at=t.verification_expires_at,
        renewal_requested_at=t.renewal_requested_at,
    )


@router.get("/verifications", response_model=list[s.VerificationOut])
def verifications(_: AdminUser, db: DB, state: Literal["pending", "verified", "rejected", "all"] = "pending"):
    stmt = select(TechnicianProfile).order_by(TechnicianProfile.verification_submitted_at.desc().nulls_last())
    if state != "all":
        wanted = TechnicianProfile.verification_status == VerificationStatus(state)
        # Verified technicians asking for their yearly check wait in the same queue.
        stmt = stmt.where(or_(wanted, TechnicianProfile.renewal_requested_at.is_not(None)) if state == "pending" else wanted)
    return [_verification_out(t) for t in db.scalars(stmt).unique().all()]


@router.post("/verifications/{profile_id}", response_model=s.VerificationOut)
def decide_verification(profile_id: str, data: s.VerificationDecisionIn, admin: AdminUser, db: DB):
    tech = db.get(TechnicianProfile, parse_uuid(profile_id, "Technician"))
    if tech is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Technician not found")
    new = VerificationStatus(data.status)
    if new == VerificationStatus.VERIFIED and not tech.onboarding_complete:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "This technician hasn't finished onboarding (email code, profile photo and workplace location).",
        )
    if new == VerificationStatus.VERIFIED and data.checks is not None and tech.verification_checks and "Identity match" not in data.checks:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Check the technician's identity before verifying them")
    tech.verification_status = new
    tech.renewal_requested_at = tech.verification_reminded_at = None
    if new != VerificationStatus.VERIFIED:
        tech.verification_expires_at = None
        tech.verification_checks = [{**c, "passed": False} for c in tech.verification_checks or []]
    if data.note:
        tech.verification_note = data.note
    if new == VerificationStatus.VERIFIED:
        tech.verified_at = utcnow()
        tech.verification_expires_at = tech.verified_at + timedelta(days=get_settings().verification_valid_days)
        tech.verification_checks = [
            {**c, "passed": data.checks is None or c.get("label") in data.checks} for c in tech.verification_checks or []
        ]
        title, detail, tone = "Technician verified", f"{tech.user.name} passed verification.", ActivityTone.GREEN
        user_msg = "You're verified! Your profile is now live in the marketplace."
    elif new == VerificationStatus.REJECTED:
        title, detail, tone = "Verification rejected", f"{tech.user.name}: {data.note or 'requirements not met'}.", ActivityTone.RED
        user_msg = f"Your verification was not approved. {data.note or ''}".strip()
    else:
        tech.verified_at = None
        title, detail, tone = "Verification reopened", f"{tech.user.name} moved back to review.", ActivityTone.AMBER
        user_msg = "Your verification is being reviewed again."
    notify(db, tech.user_id, NotificationKind.VERIFICATION, title, user_msg, "/technician/dashboard")
    log_activity(db, f"verification.{new.value}", title, detail, tone, admin.id)
    db.commit()
    db.refresh(tech)
    return _verification_out(tech)


@router.get("/requests", response_model=s.Page[s.AdminRequestOut])
def list_requests(
    _: AdminUser,
    db: DB,
    status_filter: RequestStatus | None = Query(default=None, alias="status"),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
):
    stmt = select(RepairRequest)
    if status_filter:
        stmt = stmt.where(RepairRequest.status == status_filter)
    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    rows = db.scalars(stmt.order_by(RepairRequest.created_at.desc()).limit(limit).offset(offset)).unique().all()
    items = [
        s.AdminRequestOut(
            id=str(r.id),
            code=r.code,
            customer=r.customer.name,
            technician=r.technician.user.name,
            device=r.device,
            category=r.category_slug,
            city=r.location,
            created_at=r.created_at,
            amount=dollars(r.estimate_cents),
            status=r.status,
        )
        for r in rows
    ]
    return s.Page(items=items, total=total, limit=limit, offset=offset)


@router.get("/moderation", response_model=list[s.ModerationItemOut])
def moderation_queue(_: AdminUser, db: DB):
    items = (
        [
            s.ModerationItemOut(
                id=f"review:{r.id}",
                kind="review",
                author=r.customer.name,
                target=r.technician.user.name,
                rating=r.rating,
                reason=f"Flagged: {r.flag_reason or 'needs review'}",
                excerpt=r.comment,
                created_at=r.updated_at,
            )
            for r in db.scalars(select(Review).where(Review.status == ReviewStatus.FLAGGED)).unique().all()
        ]
        + [
            s.ModerationItemOut(
                id=f"comment:{c.id}",
                kind="comment",
                author=c.author.name,
                target=c.technician.user.name,
                rating=None,
                reason=c.flag_reason or "Needs checking",
                excerpt=c.body,
                created_at=c.updated_at,
            )
            for c in db.scalars(select(TechnicianComment).where(TechnicianComment.status == ReviewStatus.FLAGGED)).unique().all()
        ]
        + [
            s.ModerationItemOut(
                id=f"report:{r.id}",
                kind="report",
                author=r.reporter.name,
                target=r.target,
                rating=None,
                reason=r.reason,
                excerpt=r.details,
                created_at=r.created_at,
            )
            for r in db.scalars(select(Report).where(Report.status == ReportStatus.OPEN)).unique().all()
        ]
    )
    return sorted(items, key=lambda i: aware(i.created_at), reverse=True)


@router.post("/moderation/{item_id}", response_model=s.Ok)
def moderate(item_id: str, data: s.ModerationActionIn, admin: AdminUser, db: DB):
    kind, _, raw_id = item_id.partition(":")
    if kind == "review":
        review = db.get(Review, parse_uuid(raw_id, "Review"))
        if review is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Review not found")
        if data.action not in ("approve", "hide"):
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Reviews can be approved or hidden")
        review.held = False
        review.status = ReviewStatus.VISIBLE if data.action == "approve" else ReviewStatus.HIDDEN
        db.flush()
        recalculate_rating(db, review.technician)
        message = "Review restored" if data.action == "approve" else "Review hidden from the profile"
        log_activity(
            db,
            f"review.{data.action}",
            "Review moderated",
            f"{admin.name}: {message.lower()} on {review.technician.user.name}.",
            ActivityTone.BRAND,
            admin.id,
        )
    elif kind == "comment":
        comment = db.get(TechnicianComment, parse_uuid(raw_id, "Comment"))
        if comment is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Comment not found")
        if data.action not in ("approve", "hide"):
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Comments can be approved or hidden")
        approved, about = data.action == "approve", comment.technician.user.name
        if comment.held:  # the author was told it would be checked, so tell them the result
            title = "Your comment is published" if approved else "Your comment wasn't published"
            detail = f"Your comment on {about}'s profile is now public." if approved else "It doesn't follow the Koresha terms."
            notify(db, comment.author_id, NotificationKind.REVIEW, title, detail, f"/technicians/{comment.technician.slug}#comments")
        comment.held = False
        comment.status = ReviewStatus.VISIBLE if approved else ReviewStatus.HIDDEN
        message = "Comment is public" if approved else "Comment hidden from the profile"
        detail = f"{admin.name}: {message.lower()} on {about}."
        log_activity(db, f"comment.{data.action}", "Comment moderated", detail, ActivityTone.BRAND, admin.id)
    elif kind == "report":
        report = db.get(Report, parse_uuid(raw_id, "Report"))
        if report is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Report not found")
        if data.action not in ("resolve", "dismiss"):
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Reports can be resolved or dismissed")
        report.status = ReportStatus.RESOLVED if data.action == "resolve" else ReportStatus.DISMISSED
        report.resolution = data.note
        notify(
            db,
            report.reporter_id,
            NotificationKind.SYSTEM,
            f"Report {report.status.value}",
            data.note or f"Your report about {report.target} was {report.status.value}.",
        )
        message = f"Report {report.status.value}"
        log_activity(
            db,
            f"report.{report.status.value}",
            message,
            f"{admin.name} {report.status.value} a report on {report.target}.",
            ActivityTone.GREEN,
            admin.id,
        )
    else:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Moderation item not found")
    db.commit()
    return s.Ok(message=message)


# ----------------------------------------------------------------------- payouts


def _payout_out(p: Payout) -> s.AdminPayoutOut:
    return s.AdminPayoutOut(
        id=str(p.id),
        code=f"PO-{p.number}",
        created_at=p.created_at,
        jobs=p.jobs,
        amount=dollars(p.amount_cents),
        method=p.method,
        status=p.status,
        processed_at=p.processed_at,
        reference=p.reference,
        technician_name=p.technician.user.name,
        technician_slug=p.technician.slug,
        technician_email=p.technician.user.email,
    )


@router.get("/payouts", response_model=list[s.AdminPayoutOut])
def payouts(_: AdminUser, db: DB, state: Literal["pending", "all"] = "pending", limit: int = Query(default=100, ge=1, le=500)):
    stmt = select(Payout).order_by(Payout.created_at.desc()).limit(limit)
    if state == "pending":
        stmt = stmt.where(Payout.status == PayoutStatus.PENDING)
    return [_payout_out(p) for p in db.scalars(stmt).unique().all()]


@router.post("/payouts/{payout_id}", response_model=s.AdminPayoutOut)
def decide_payout(payout_id: str, data: s.PayoutDecisionIn, admin: AdminUser, db: DB):
    """Record that the money was sent (with the transfer reference), or reject the request."""
    payout = db.get(Payout, parse_uuid(payout_id, "Payout"))
    if payout is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Payout not found")
    if payout.status != PayoutStatus.PENDING:
        raise HTTPException(status.HTTP_409_CONFLICT, f"This payout is already {payout.status.value}")
    reference = (data.reference or "").strip() or None
    if data.action == "paid" and reference is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Enter the transfer reference")
    payout.status = PayoutStatus.PAID if data.action == "paid" else PayoutStatus.REJECTED
    payout.processed_at = utcnow()
    payout.reference = reference
    amount = money_label(payout.amount_cents)
    if payout.status == PayoutStatus.PAID:
        title, detail = "Payout sent", f"{amount} was sent to {payout.method}. Reference: {reference}."
    else:
        title = "Payout rejected"
        detail = f"{amount} is back in your available balance." + (f" Reason: {reference}" if reference else "")
    notify(db, payout.technician.user_id, NotificationKind.PAYOUT, title, detail, "/technician/dashboard?section=earnings")
    log_activity(
        db,
        f"payout.{payout.status.value}",
        title,
        f"{admin.name}: PO-{payout.number} ({amount}) for {payout.technician.user.name}.",
        ActivityTone.GREEN if payout.status == PayoutStatus.PAID else ActivityTone.RED,
        admin.id,
    )
    db.commit()
    db.refresh(payout)
    return _payout_out(payout)


def _demo_data_out(plan: Plan) -> s.DemoDataOut:
    return s.DemoDataOut(
        accounts=len(plan.users),
        items=[s.DemoDataCount(label=label, count=count) for label, count in plan.counts.items() if count],
        real_technicians_affected=len(plan.real_technicians_reviewed),
    )


@router.post("/demo-data/samples", response_model=s.DemoDataOut, status_code=status.HTTP_201_CREATED)
def add_samples(admin: AdminUser, db: DB):
    """Add the labelled sample technicians so the marketplace isn't empty before real technicians join."""
    added = add_sample_technicians(db)
    if not added:
        raise HTTPException(status.HTTP_409_CONFLICT, "The sample technicians are already on the site")
    log_activity(
        db,
        "demo.samples_added",
        "Sample technicians added",
        f"{admin.name} added {added} sample technician profiles.",
        ActivityTone.BRAND,
        admin.id,
    )
    db.commit()
    return _demo_data_out(build_plan(db))


@router.get("/demo-data", response_model=s.DemoDataOut)
def demo_data(_: AdminUser, db: DB):
    """Everything that belongs to the sample @demo.koresha accounts created by `python -m app.seed`."""
    return _demo_data_out(build_plan(db))


@router.post("/demo-data/delete", response_model=s.DemoDataOut)
def delete_demo_data(_: s.DemoDataDeleteIn, admin: AdminUser, db: DB):
    """Permanently delete every demo account and everything attached to it, in one transaction."""
    if admin.email.lower().endswith(f"@{DEMO_DOMAIN}"):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "You are signed in with a demo account. Sign in with your own administrator account to remove demo data.",
        )
    plan = build_plan(db)
    removed = _demo_data_out(plan)
    if not plan.users:
        return removed
    apply_plan(db, plan)
    summary = ", ".join(f"{item.count} {item.label}" for item in removed.items)
    log_activity(db, "demo.deleted", "Demo data removed", f"{admin.name} removed the sample data: {summary}.", ActivityTone.RED, admin.id)
    db.commit()
    return removed


@router.get("/activity", response_model=list[s.ActivityOut])
def activity(_: AdminUser, db: DB, limit: int = Query(default=50, ge=1, le=200)):
    rows = db.scalars(select(ActivityEvent).order_by(ActivityEvent.created_at.desc()).limit(limit)).all()
    return [
        s.ActivityOut(id=str(a.id), action=a.action, title=a.title, detail=a.detail, tone=a.tone.value, created_at=a.created_at)
        for a in rows
    ]
