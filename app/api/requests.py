from fastapi import APIRouter, HTTPException, Query, Request, status
from sqlalchemy import select

from app import schemas as s
from app.api.public import LISTED_STATUSES
from app.core.deps import DB, CurrentUser, VerifiedCustomer, parse_uuid
from app.core.enums import (
    AccountStatus,
    ActivityTone,
    NotificationKind,
    RequestStatus,
    UserRole,
)
from app.core.ratelimit import limiter
from app.core.security import aware, utcnow
from app.models import (
    Conversation,
    Message,
    RepairRequest,
    RequestUpdate,
    Review,
    TechnicianProfile,
    TechnicianService,
    User,
)
from app.services.core import (
    cents,
    log_activity,
    notify,
    recalculate_rating,
    request_out,
    requests_out,
    review_out,
    with_unique_number,
)
from app.services.reminders import format_when, is_urgent, request_details
from app.services.samples import ensure_bookable

router = APIRouter(prefix="/requests", tags=["repair requests"])

# Which status changes each role may perform, keyed by current status.
TECH_TRANSITIONS = {
    RequestStatus.PENDING: {RequestStatus.ACCEPTED, RequestStatus.DECLINED},
    RequestStatus.ACCEPTED: {RequestStatus.IN_PROGRESS, RequestStatus.CANCELLED},
    RequestStatus.IN_PROGRESS: {RequestStatus.COMPLETED},
}
CUSTOMER_TRANSITIONS = {
    RequestStatus.PENDING: {RequestStatus.CANCELLED},
    RequestStatus.ACCEPTED: {RequestStatus.CANCELLED},
}
STATUS_STEP = {RequestStatus.ACCEPTED: 1, RequestStatus.IN_PROGRESS: 2, RequestStatus.COMPLETED: 5}
STATUS_TEXT = {
    RequestStatus.ACCEPTED: "accepted your request",
    RequestStatus.DECLINED: "declined your request",
    RequestStatus.IN_PROGRESS: "started working on your repair",
    RequestStatus.COMPLETED: "marked your repair as complete",
    RequestStatus.CANCELLED: "cancelled the request",
}


def load_request(db: DB, request_id: str, user: User) -> RepairRequest:
    req = db.get(RepairRequest, parse_uuid(request_id, "Request"))
    if req is None or not can_view(req, user):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Request not found")
    return req


def can_view(req: RepairRequest, user: User) -> bool:
    return user.role == UserRole.ADMIN or req.customer_id == user.id or req.technician.user_id == user.id


def ensure_conversation(db: DB, req: RepairRequest) -> Conversation:
    conv = db.scalar(select(Conversation).where(Conversation.request_id == req.id))
    if conv is None:
        conv = Conversation(customer_id=req.customer_id, technician_user_id=req.technician.user_id, request_id=req.id)
        db.add(conv)
        db.flush()
    return conv


@router.post("", response_model=s.RequestOut, status_code=status.HTTP_201_CREATED)
@limiter.limit("20/hour")
def create_request(request: Request, data: s.RequestCreateIn, user: VerifiedCustomer, db: DB):
    tech = db.scalar(select(TechnicianProfile).where(TechnicianProfile.slug == data.technician_id))
    if tech is None or tech.verification_status not in LISTED_STATUSES or tech.user.status != AccountStatus.ACTIVE:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Technician not found")
    ensure_bookable(tech.user)
    if data.service_mode.value not in (tech.service_modes or []):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "This technician does not offer that service mode")

    service = None
    if data.service_id:
        service = db.get(TechnicianService, parse_uuid(data.service_id, "Service"))
    if service is None:
        service = db.scalar(
            select(TechnicianService).where(TechnicianService.technician_id == tech.id, TechnicianService.name == data.service_name)
        )
    if service is not None and service.technician_id != tech.id:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Service does not belong to this technician")
    if data.preferred_at is not None and aware(data.preferred_at) < utcnow():
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Preferred time must be in the future")

    category = (service.category_slug if service else None) or (tech.category_slugs or ["general-maintenance"])[0]
    req = with_unique_number(
        db,
        RepairRequest,
        lambda n: RepairRequest(
            number=n,
            customer_id=user.id,
            technician_id=tech.id,
            service_id=service.id if service else None,
            service_name=service.name if service else data.service_name,
            category_slug=category,
            device=data.device,
            issue=data.issue,
            service_mode=data.service_mode,
            location=data.location or user.city or tech.user.city or "",
            preferred_at=data.preferred_at,
            contact_name=data.contact_name,
            contact=data.contact,
            estimate_cents=service.price_cents if service else 0,
        ),
    )
    db.add(
        RequestUpdate(
            request_id=req.id,
            author_id=user.id,
            status=RequestStatus.PENDING,
            text=f"Request sent. {tech.user.first_name} usually replies {tech.response_time.lower()}.",
        )
    )
    conv = ensure_conversation(db, req)
    db.add(
        Message(
            conversation_id=conv.id,
            sender_id=user.id,
            body=f"Hi {tech.user.first_name}, I just requested {req.service_name} for my {req.device}. {data.issue}"[:5000],
        )
    )
    conv.last_message_at = utcnow()
    urgent = is_urgent(req.preferred_at)
    notify(
        db,
        tech.user_id,
        NotificationKind.REQUEST,
        f"Urgent request from {user.name}" if urgent else f"New request from {user.name}",
        (
            f"{user.first_name} needs a {req.service_name} for their {req.device} by {format_when(req.preferred_at)}. "
            "Accept or decline it soon."
            if urgent and req.preferred_at
            else f"{req.device} · {req.service_name}"
        ),
        "/technician/dashboard?section=jobs",
        email=urgent,
        details=request_details(req) if urgent else (),
    )
    log_activity(
        db,
        "request.created",
        "New request",
        f"{user.name} requested {req.service_name} from {tech.user.name}.",
        ActivityTone.BRAND,
        user.id,
    )
    db.commit()
    db.refresh(req)
    return request_out(db, req, user)


@router.get("", response_model=list[s.RequestOut])
def my_requests(
    user: CurrentUser,
    db: DB,
    status_filter: RequestStatus | None = Query(default=None, alias="status"),
    limit: int = Query(default=100, ge=1, le=500),
):
    stmt = select(RepairRequest).order_by(RepairRequest.created_at.desc())
    if user.role == UserRole.CUSTOMER:
        stmt = stmt.where(RepairRequest.customer_id == user.id)
    elif user.role == UserRole.TECHNICIAN:
        stmt = stmt.join(TechnicianProfile, TechnicianProfile.id == RepairRequest.technician_id).where(TechnicianProfile.user_id == user.id)
    if status_filter:
        stmt = stmt.where(RepairRequest.status == status_filter)
    return requests_out(db, list(db.scalars(stmt.limit(limit)).unique().all()), user)


@router.get("/{request_id}", response_model=s.RequestOut)
def get_request(request_id: str, user: CurrentUser, db: DB):
    return request_out(db, load_request(db, request_id, user), user)


@router.post("/{request_id}/status", response_model=s.RequestOut)
def change_status(request_id: str, data: s.RequestStatusIn, user: CurrentUser, db: DB):
    req = load_request(db, request_id, user)
    is_tech = req.technician.user_id == user.id
    is_customer = req.customer_id == user.id
    if user.role == UserRole.ADMIN:
        allowed = {RequestStatus.CANCELLED} if req.status not in (RequestStatus.COMPLETED, RequestStatus.CANCELLED) else set()
    elif is_tech:
        allowed = TECH_TRANSITIONS.get(req.status, set())
    elif is_customer:
        allowed = CUSTOMER_TRANSITIONS.get(req.status, set())
    else:
        allowed = set()
    if data.status not in allowed:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"Cannot change a {req.status.value.replace('_', ' ')} request to {data.status.value.replace('_', ' ')}",
        )

    now = utcnow()
    req.status = data.status
    req.step = max(req.step, STATUS_STEP.get(data.status, req.step))
    if data.status == RequestStatus.ACCEPTED:
        req.accepted_at = now
        if data.estimate is not None:
            req.estimate_cents = cents(data.estimate)
    elif data.status == RequestStatus.COMPLETED:
        req.completed_at = now
        req.technician.completed_jobs += 1
    elif data.status == RequestStatus.CANCELLED:
        req.cancelled_at = now

    actor = "You" if is_customer else user.name
    text = data.note or f"{actor} {STATUS_TEXT[data.status]}."
    db.add(RequestUpdate(request_id=req.id, author_id=user.id, text=text, status=data.status))

    if is_customer:
        notify(
            db,
            req.technician.user_id,
            NotificationKind.REQUEST,
            f"{req.code} cancelled",
            f"{user.name} cancelled {req.service_name} for {req.device}.",
            "/technician/dashboard?section=jobs",
        )
    else:
        title = f"{req.technician.user.name} {STATUS_TEXT[data.status]}" if is_tech else f"{req.code} was cancelled by Koresha"
        notify(
            db,
            req.customer_id,
            NotificationKind.REQUEST,
            title,
            f"{req.device} · {req.service_name}",
            "/customer/dashboard?section=requests",
        )
        if data.status == RequestStatus.COMPLETED:
            notify(
                db,
                req.customer_id,
                NotificationKind.REVIEW,
                "Confirm your repair",
                f"Check your {req.device}, confirm the repair, then tell others how {req.technician.user.first_name} did.",
                "/customer/dashboard?section=requests",
            )
    if data.status in (RequestStatus.COMPLETED, RequestStatus.CANCELLED):
        tone = ActivityTone.GREEN if data.status == RequestStatus.COMPLETED else ActivityTone.RED
        log_activity(
            db,
            f"request.{data.status.value}",
            f"Repair {data.status.value}",
            f"{req.code} ({req.device}) — {req.technician.user.name} / {req.customer.name}.",
            tone,
            user.id,
        )
    db.commit()
    db.refresh(req)
    return request_out(db, req, user)


@router.post("/{request_id}/updates", response_model=s.RequestOut)
def post_progress(request_id: str, data: s.RequestProgressIn, user: CurrentUser, db: DB):
    req = load_request(db, request_id, user)
    if req.technician.user_id != user.id:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only the assigned technician can post progress updates")
    if req.status not in (RequestStatus.ACCEPTED, RequestStatus.IN_PROGRESS):
        raise HTTPException(status.HTTP_409_CONFLICT, "Progress can only be posted on active repairs")
    if data.step is not None:
        if data.step == 5:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Mark the job complete to finish it")
        req.step = max(req.step, data.step)
        if data.step >= 2 and req.status == RequestStatus.ACCEPTED:
            req.status = RequestStatus.IN_PROGRESS
    db.add(RequestUpdate(request_id=req.id, author_id=user.id, text=data.text))
    notify(
        db,
        req.customer_id,
        NotificationKind.REQUEST,
        f"Repair update from {user.first_name}",
        data.text,
        "/customer/dashboard?section=requests",
    )
    db.commit()
    db.refresh(req)
    return request_out(db, req, user)


@router.post("/{request_id}/confirm", response_model=s.RequestOut)
def confirm_completion(request_id: str, user: VerifiedCustomer, db: DB):
    """The customer confirms the repair is done. Only confirmed jobs reach the technician's balance."""
    req = load_request(db, request_id, user)
    if req.customer_id != user.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Request not found")
    if req.status != RequestStatus.COMPLETED:
        raise HTTPException(status.HTTP_409_CONFLICT, "You can confirm a repair once the technician marks it complete")
    if req.confirmed_at is None:
        req.confirmed_at = utcnow()
        db.add(RequestUpdate(request_id=req.id, author_id=user.id, text="You confirmed the repair is complete."))
        notify(
            db,
            req.technician.user_id,
            NotificationKind.REQUEST,
            f"{user.first_name} confirmed {req.code}",
            f"{req.device} · {req.service_name}. The amount is now in your available balance.",
            "/technician/dashboard?section=earnings",
        )
        db.commit()
        db.refresh(req)
    return request_out(db, req, user)


@router.post("/{request_id}/review", response_model=s.ReviewOut, status_code=status.HTTP_201_CREATED)
def review_request(request_id: str, data: s.ReviewCreateIn, user: VerifiedCustomer, db: DB):
    req = load_request(db, request_id, user)
    if req.customer_id != user.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Request not found")
    if req.status != RequestStatus.COMPLETED:
        raise HTTPException(status.HTTP_409_CONFLICT, "You can review a repair once it is completed")
    if db.scalar(select(Review.id).where(Review.request_id == req.id)):
        raise HTTPException(status.HTTP_409_CONFLICT, "You already reviewed this repair")
    review = Review(
        request_id=req.id, customer_id=user.id, technician_id=req.technician_id, device=req.device, rating=data.rating, comment=data.comment
    )
    db.add(review)
    db.flush()
    recalculate_rating(db, req.technician)
    notify(
        db,
        req.technician.user_id,
        NotificationKind.REVIEW,
        f"New {data.rating}-star review",
        f"{user.name} reviewed {req.service_name}.",
        "/technician/dashboard?section=reviews",
    )
    db.commit()
    db.refresh(review)
    return review_out(review)
