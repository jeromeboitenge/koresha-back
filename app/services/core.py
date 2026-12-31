"""Shared domain helpers: serialization, notifications, activity, aggregates."""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable, Sequence
from datetime import datetime, timedelta
from typing import TypeVar

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, noload

from app import schemas as s
from app.core.config import get_settings
from app.core.enums import (
    AccountStatus,
    ActivityTone,
    DisputeOutcome,
    DisputeStatus,
    NotificationKind,
    PaymentStatus,
    RequestStatus,
    ReviewStatus,
    UserRole,
    VerificationStatus,
)
from app.core.security import aware, utcnow
from app.models import (
    ActivityEvent,
    Conversation,
    Dispute,
    Notification,
    Payment,
    RepairRequest,
    RequestUpdate,
    Review,
    ServiceCategory,
    TechnicianProfile,
    TechnicianService,
    User,
    WorkSample,
)
from app.services import currency, handover
from app.services.availability import working_hours
from app.services.notify_email import PendingEmail, queue_email
from app.services.pricing import items_out
from app.services.push import PendingPush, queue_push
from app.services.ranking import badges
from app.services.samples import bookable, is_sample
from app.services.stats import response_label
from app.services.trust import trust_of

log = logging.getLogger("koresha.core")

ONLINE_WINDOW = timedelta(minutes=5)
T = TypeVar("T")


def cents(value: float) -> int:
    return int(round(value * 100))


def dollars(value: int) -> float:
    return round(value / 100, 2)


def money_label(value_cents: int, note: str | None = None) -> str:
    return currency.money_label(value_cents, note)


def is_online(user: User) -> bool:
    return user.last_seen_at is not None and utcnow() - aware(user.last_seen_at) < ONLINE_WINDOW


def with_unique_number(db: Session, model, build: Callable[[int], T], attempts: int = 5) -> T:
    """Insert a row with the next human-friendly sequential number, retrying on races."""
    for _ in range(attempts):
        current = db.scalar(select(func.max(model.number))) or 0
        obj = build(current + 1)
        try:
            with db.begin_nested():
                db.add(obj)
                db.flush()
            return obj
        except IntegrityError:
            continue
    raise RuntimeError("Could not allocate a reference number")


# ---------------------------------------------------------------- notifications


def notify(
    db: Session,
    user_id: uuid.UUID,
    kind: NotificationKind,
    title: str,
    detail: str,
    link: str | None = None,
    *,
    email: bool = False,
    details: tuple[tuple[str, str], ...] = (),
) -> None:
    """In-app notification. Pass email=True only for urgent, time-sensitive items: an email copy is
    then sent after commit, if the user's preferences allow (emails are limited, see notify_email)."""
    db.add(Notification(user_id=user_id, kind=kind, title=title[:180], detail=detail[:1000], link=link))
    queue_push(db, PendingPush(user_id=user_id, kind=kind, title=title[:180], body=detail[:240], link=link))
    if email:
        queue_email(
            db,
            PendingEmail(user_id=user_id, kind=kind, title=title[:180], detail=detail[:1000], link=link, details=details),
        )


def log_activity(db: Session, action: str, title: str, detail: str, tone: ActivityTone, actor_id: uuid.UUID | None = None) -> None:
    db.add(ActivityEvent(action=action, title=title[:180], detail=detail[:1000], tone=tone, actor_id=actor_id))


def apply_main_admin(user: User) -> bool:
    """Make the configured main admin an active administrator. Returns True if anything changed.

    Only applies once the account has proved it owns the address (verified email), so nobody can
    claim admin rights by signing up with the owner's email first. Technician accounts are left
    alone: converting them would orphan their technician profile.
    """
    from app.core.config import get_settings

    main = get_settings().main_admin_email.strip().lower()
    if not main or user.email.lower() != main or not user.email_verified:
        return False
    if user.role == UserRole.TECHNICIAN:
        log.warning("MAIN_ADMIN_EMAIL %s belongs to a technician account; not promoting it", user.email)
        return False
    changed = user.role != UserRole.ADMIN or user.status != AccountStatus.ACTIVE
    user.role = UserRole.ADMIN
    user.status = AccountStatus.ACTIVE
    user.status_reason = None
    return changed


def ensure_main_admin(db: Session) -> None:
    """Called at startup: promote the main admin account if it already exists."""
    from app.core.config import get_settings

    main = get_settings().main_admin_email.strip().lower()
    if not main:
        return
    user = db.scalar(select(User).where(func.lower(User.email) == main))
    if user is None:
        log.info("Main admin %s has no account yet", main)
    elif not user.email_verified:
        log.warning("Main admin %s hasn't verified their email; reset the password once to verify it", main)
    elif apply_main_admin(user):
        db.commit()
        log.info("Promoted %s to main administrator", main)


def notify_admins(db: Session, kind: NotificationKind, title: str, detail: str, link: str | None = None, *, email: bool = False) -> None:
    for admin_id in db.scalars(select(User.id).where(User.role == UserRole.ADMIN, User.status == AccountStatus.ACTIVE)):
        notify(db, admin_id, kind, title, detail, link, email=email)


def announce_if_onboarded(db: Session, tech: TechnicianProfile, was_complete: bool) -> None:
    """Tell admins (in-app and by email) once a technician finishes onboarding and can be reviewed."""
    if was_complete or not tech.onboarding_complete:
        return
    notify_admins(
        db,
        NotificationKind.VERIFICATION,
        "Technician ready for review",
        f"{tech.user.name} confirmed their email, added a photo and pinned their workshop.",
        "/admin/dashboard?section=verifications",
    )
    log_activity(
        db,
        "verification.ready",
        "Ready for review",
        f"{tech.user.name} finished onboarding.",
        ActivityTone.AMBER,
        tech.user_id,
    )


# --------------------------------------------------------------------- ratings


def recalculate_rating(db: Session, technician: TechnicianProfile) -> None:
    row = db.execute(
        select(func.count(Review.id), func.avg(Review.rating)).where(
            Review.technician_id == technician.id, Review.status != ReviewStatus.HIDDEN, Review.held.is_(False)
        )
    ).one()
    technician.review_count = row[0] or 0
    technician.rating_average = round(float(row[1] or 0), 2)


def rating_breakdown(db: Session, technician_id: uuid.UUID) -> list[int]:
    counts = dict(
        db.execute(
            select(Review.rating, func.count(Review.id))
            .where(Review.technician_id == technician_id, Review.status != ReviewStatus.HIDDEN, Review.held.is_(False))
            .group_by(Review.rating)
        ).all()
    )
    return [counts.get(star, 0) for star in (5, 4, 3, 2, 1)]


# ------------------------------------------------------------------ serializers


def user_out(user: User) -> s.UserOut:
    tech = user.technician if user.role == UserRole.TECHNICIAN else None
    return s.UserOut(
        id=str(user.id),
        email=user.email,
        name=user.name,
        first_name=user.first_name,
        last_name=user.last_name,
        initials=user.initials,
        phone=user.phone,
        city=user.city,
        role=user.role,
        status=user.status,
        avatar_url=user.avatar_url,
        email_verified=user.email_verified,
        technician_slug=tech.slug if tech else None,
        verification_status=tech.verification_status if tech else None,
        preferences=user.preferences or {},
        two_factor_enabled=user.two_factor_enabled_at is not None,
        created_at=user.created_at,
    )


def service_out(service: TechnicianService) -> s.ServiceItemOut:
    return s.ServiceItemOut(
        id=str(service.id),
        name=service.name,
        price=dollars(service.price_cents),
        price_label=money_label(service.price_cents, service.price_note),
        duration=service.duration,
        category=service.category_slug,
    )


def review_out(review: Review) -> s.ReviewOut:
    return s.ReviewOut(
        id=str(review.id),
        author=review.customer.name,
        author_initials=review.customer.initials,
        rating=review.rating,
        created_at=review.created_at,
        device=review.device,
        comment=review.comment,
        reply=review.reply,
        photos=list(review.photos or []),
        request_id=str(review.request_id) if review.request_id else None,
        technician_id=review.technician.slug,
        technician_name=review.technician.user.name,
        status=review.status,
        edited_at=review.edited_at,
    )


def _card_fields(tech: TechnicianProfile) -> dict:
    services = [service_out(item) for item in tech.services]
    can_book = bookable(tech.user)  # False only for sample profiles on the live site
    return dict(
        id=tech.slug,
        name=tech.user.name,
        avatar=tech.user.avatar_url,
        title=tech.title,
        location=tech.user.city or "",
        verified=tech.verification_status == VerificationStatus.VERIFIED and can_book,
        rating=float(tech.rating_average or 0),
        review_count=tech.review_count,
        experience_years=tech.years_experience,
        completed_jobs=tech.completed_jobs,
        response_time=response_label(tech.response_minutes) or tech.response_time,
        response_minutes=tech.response_minutes,
        response_rate=tech.response_rate,
        badges=badges(float(tech.rating_average or 0), tech.review_count, tech.completed_jobs, tech.response_minutes, tech.response_rate),
        service_radius_km=tech.service_radius_km,
        reliability=tech.reliability,
        categories=list(tech.category_slugs or []),
        specialization=tech.specialization,
        skills=list(tech.skills or []),
        services=services,
        starting_price=min((item.price for item in services), default=0),
        available_today=tech.available_today,
        next_available="Today" if tech.available_today else tech.next_available,
        service_modes=list(tech.service_modes or []),
        sample=is_sample(tech.user),
        bookable=can_book,
    )


def technician_card(tech: TechnicianProfile) -> s.TechnicianCardOut:
    return s.TechnicianCardOut(**_card_fields(tech))


def technician_detail(db: Session, tech: TechnicianProfile, review_limit: int = 20) -> dict:
    reviews = db.scalars(
        select(Review)
        .where(Review.technician_id == tech.id, Review.status != ReviewStatus.HIDDEN, Review.held.is_(False))
        .order_by(Review.created_at.desc())
        .limit(review_limit)
    ).all()
    samples = db.scalars(
        select(WorkSample)
        .where(WorkSample.technician_id == tech.id, WorkSample.status == "approved")
        .order_by(WorkSample.created_at.desc())
        .limit(12)
    ).all()
    return dict(
        **_card_fields(tech),
        trust=trust_of(tech),
        latitude=tech.latitude,
        longitude=tech.longitude,
        bio=tech.bio,
        languages=list(tech.languages or []),
        certifications=list(tech.certifications or []),
        rating_breakdown=rating_breakdown(db, tech.id),
        member_since=tech.user.created_at,
        warranty_days=tech.warranty_days,
        working_hours=working_hours(tech),
        reviews=[review_out(r) for r in reviews],
        verified_checks=passed_checks(tech),
        verified_at=tech.verified_at if passed_checks(tech) else None,
        work_samples=[work_sample_out(w) for w in samples],
    )


def passed_checks(tech: TechnicianProfile) -> list[str]:
    """The checks behind the badge. Sample profiles on the live site were never checked."""
    if tech.verification_status != VerificationStatus.VERIFIED or not bookable(tech.user):
        return []
    return [c["label"] for c in tech.verification_checks or [] if c.get("passed")]


def work_sample_out(w: WorkSample) -> s.WorkSampleOut:
    return s.WorkSampleOut(
        id=str(w.id),
        before_url=w.before_url,
        after_url=w.after_url,
        caption=w.caption,
        device=w.request.device,
        service=w.request.service_name,
        status=w.status,
        created_at=w.created_at,
    )


def category_out(category: ServiceCategory, technician_count: int, average_rating: float) -> s.CategoryOut:
    return s.CategoryOut(
        id=category.slug,
        name=category.name,
        short_name=category.short_name,
        description=category.description,
        starting_price=dollars(category.starting_price_cents),
        turnaround=category.turnaround,
        common_fixes=list(category.common_fixes or []),
        technician_count=technician_count,
        repairs=[s.RepairPrice(**item) for item in category.repairs or []],
        popular_devices=list(category.popular_devices or []),
        average_rating=round(average_rating, 1),
    )


def requests_out(db: Session, reqs: list[RepairRequest], viewer: User) -> list[s.RequestOut]:
    """Serialize many requests with two batched lookups instead of two queries per row."""
    ids = [r.id for r in reqs]
    reviewed = set(db.scalars(select(Review.request_id).where(Review.request_id.in_(ids)))) if ids else set()
    conversations = (
        dict(db.execute(select(Conversation.request_id, Conversation.id).where(Conversation.request_id.in_(ids))).all()) if ids else {}
    )
    latest: dict[uuid.UUID, Dispute] = {}
    if ids:
        for d in db.scalars(select(Dispute).where(Dispute.request_id.in_(ids)).order_by(Dispute.created_at, Dispute.number)).unique():
            latest[d.request_id] = d
    payments: dict[uuid.UUID, Payment] = {}
    if ids:
        for p in db.scalars(select(Payment).where(Payment.request_id.in_(ids)).order_by(Payment.created_at, Payment.number)).unique():
            # The latest attempt, except that one that went through is never hidden by a failed one.
            if p.request_id not in payments or payments[p.request_id].status != PaymentStatus.SUCCEEDED:
                payments[p.request_id] = p
    updates: dict[uuid.UUID, list[RequestUpdate]] = {}
    if ids:
        for u in db.scalars(select(RequestUpdate).where(RequestUpdate.request_id.in_(ids)).order_by(RequestUpdate.created_at.desc())):
            updates.setdefault(u.request_id, []).append(u)
    samples = (
        {w.request_id: w for w in db.scalars(select(WorkSample).where(WorkSample.request_id.in_(ids)).options(noload(WorkSample.request)))}
        if ids
        else {}
    )
    group_ids = {r.group_id for r in reqs if r.group_id}
    groups: dict[uuid.UUID, list[RequestStatus]] = {}
    if group_ids:
        for gid, st in db.execute(select(RepairRequest.group_id, RepairRequest.status).where(RepairRequest.group_id.in_(group_ids))):
            groups.setdefault(gid, []).append(st)
    out = []
    for r in reqs:
        item = _request_out(
            r, viewer, r.id in reviewed, conversations.get(r.id), latest.get(r.id), payments.get(r.id), updates.get(r.id, [])
        )
        if (w := samples.get(r.id)) is not None:
            item.work_sample = s.WorkSampleOut(
                id=str(w.id),
                before_url=w.before_url,
                after_url=w.after_url,
                caption=w.caption,
                device=r.device,
                service=r.service_name,
                status=w.status,
                created_at=w.created_at,
            )
        if r.group_id:
            statuses = groups.get(r.group_id, [])
            item.group_id = str(r.group_id)
            item.group_size = len(statuses)
            item.group_open = sum(st in OPEN_STATUSES for st in statuses) > 1 and r.status in OPEN_STATUSES
        out.append(item)
    return out


OPEN_STATUSES = (RequestStatus.PENDING, RequestStatus.ACCEPTED, RequestStatus.IN_PROGRESS)


def request_out(db: Session, req: RepairRequest, viewer: User) -> s.RequestOut:
    return requests_out(db, [req], viewer)[0]


def can_open_dispute(req: RepairRequest, latest: Dispute | None) -> bool:
    """A finished repair can be disputed before the customer confirms it, or later under its warranty."""
    if req.status != RequestStatus.COMPLETED:
        return False
    if latest is not None and (latest.status == DisputeStatus.OPEN or latest.outcome == DisputeOutcome.REFUND):
        return False
    if req.confirmed_at is None:
        return True
    # A free second repair near the end of the warranty can still be reported for a week.
    if latest is not None and latest.redone_at is not None and utcnow() - aware(latest.redone_at) < REDO_GRACE:
        return True
    until = req.warranty_until
    return until is not None and utcnow() < aware(until)


REDO_GRACE = timedelta(days=7)


def claim_due_at(d: Dispute) -> datetime | None:
    """When the technician must have acted: answered an open report, or finished the free repair."""
    settings = get_settings()
    if d.status == DisputeStatus.OPEN and d.technician_responded_at is None:
        return aware(d.created_at) + timedelta(hours=settings.claim_answer_hours)
    if d.outcome == DisputeOutcome.REDO and d.redone_at is None and d.resolved_at is not None:
        return aware(d.resolved_at) + timedelta(days=settings.claim_redo_days)
    return None


def payment_out(p: Payment) -> s.PaymentOut:
    req = p.request
    return s.PaymentOut(
        id=str(p.id),
        code=p.code,
        request_id=str(req.id),
        request_code=req.code,
        device=req.device,
        customer_name=req.customer.name,
        technician_name=req.technician.user.name,
        amount=dollars(p.amount_cents),
        currency=p.currency,
        provider=p.provider,
        phone=p.phone[:4] + "•" * max(len(p.phone) - 7, 0) + p.phone[-3:],
        status=p.status,
        failure_reason=p.failure_reason,
        paid_at=p.paid_at,
        refunded_at=p.refunded_at,
        refund_reference=p.refund_reference,
        created_at=p.created_at,
    )


def dispute_out(d: Dispute) -> s.DisputeOut:
    req = d.request
    return s.DisputeOut(
        id=str(d.id),
        code=d.code,
        request_id=str(req.id),
        request_code=req.code,
        device=req.device,
        service=req.service_name,
        amount=dollars(req.estimate_cents),
        customer_name=req.customer.name,
        technician_name=req.technician.user.name,
        reason=d.reason,
        description=d.description,
        status=d.status,
        outcome=d.outcome,
        technician_response=d.technician_response,
        technician_responded_at=d.technician_responded_at,
        resolution_note=d.resolution_note,
        resolved_at=d.resolved_at,
        accepted_by_technician=d.accepted_by_technician,
        redone_at=d.redone_at,
        due_at=claim_due_at(d),
        created_at=d.created_at,
    )


def _request_out(
    req: RepairRequest,
    viewer: User,
    has_review: bool,
    conversation_id: uuid.UUID | None,
    dispute: Dispute | None = None,
    payment: Payment | None = None,
    updates: Sequence[RequestUpdate] = (),
) -> s.RequestOut:
    # Contact details are only shared with the assigned technician once the job is accepted.
    show_contact = (
        viewer.role == UserRole.ADMIN
        or viewer.id == req.customer_id
        or req.status
        not in (
            RequestStatus.PENDING,
            RequestStatus.DECLINED,
        )
    )
    return s.RequestOut(
        id=str(req.id),
        code=req.code,
        customer_id=str(req.customer_id),
        customer_name=req.customer.name,
        customer_initials=req.customer.initials,
        technician_id=req.technician.slug,
        technician_name=req.technician.user.name,
        technician_avatar=req.technician.user.avatar_url,
        device=req.device,
        service=req.service_name,
        category=req.category_slug,
        location=req.location,
        mode=req.service_mode,
        issue=req.issue,
        estimate=dollars(req.estimate_cents),
        status=req.status,
        step=req.step,
        preferred_at=req.preferred_at,
        contact_name=req.contact_name if show_contact else None,
        contact=req.contact if show_contact else None,
        created_at=req.created_at,
        updated_at=req.updated_at,
        completed_at=req.completed_at,
        confirmed_at=req.confirmed_at,
        has_review=has_review,
        conversation_id=str(conversation_id) if conversation_id else None,
        updates=[s.RequestUpdateOut(id=str(u.id), text=u.text, created_at=u.created_at) for u in updates],
        quote=quote_out(req),
        warranty_until=req.warranty_until,
        photos=[
            s.RequestPhotoOut(
                id=str(p.id), url=p.url, stage=p.stage, by_technician=p.author_id == req.technician.user_id, created_at=p.created_at
            )
            for p in req.photos
        ],
        dispute=dispute_out(dispute) if dispute else None,
        can_dispute=viewer.id == req.customer_id and can_open_dispute(req, dispute),
        payment=payment_out(payment) if payment else None,
        price_items=items_out(req.price_items),
        handover=handover_out(req, viewer, dispute),
        device_id=str(req.device_id) if req.device_id and viewer.id == req.customer_id else None,
        for_business=req.organization_id is not None,
    )


def redo_due(dispute: Dispute | None) -> bool:
    return dispute is not None and dispute.outcome == DisputeOutcome.REDO and dispute.redone_at is None


def latest_dispute(db: Session, req: RepairRequest) -> Dispute | None:
    return db.scalar(select(Dispute).where(Dispute.request_id == req.id).order_by(Dispute.created_at.desc(), Dispute.number.desc()))


def handover_out(req: RepairRequest, viewer: User, dispute: Dispute | None) -> s.HandoverOut:
    """Only the customer ever receives the code; the technician has to ask for it in person."""
    stage = handover.next_stage(req, redo_due(dispute))
    locked = stage is not None and handover.is_locked(req)
    show = stage is not None and not locked and viewer.id == req.customer_id
    return s.HandoverOut(
        received_at=req.received_at,
        returned_at=req.returned_at,
        next=stage,
        code=handover.code_for(req, stage) if show and stage else None,
        locked=locked,
    )


def quote_out(req: RepairRequest) -> s.QuoteOut | None:
    if req.quote_cents is None or req.quote_status is None or req.quote_sent_at is None:
        return None
    return s.QuoteOut(
        amount=dollars(req.quote_cents),
        items=items_out(req.quote_items),
        note=req.quote_note,
        status=req.quote_status,
        sent_at=req.quote_sent_at,
        responded_at=req.quote_responded_at,
    )
