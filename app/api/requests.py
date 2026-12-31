import uuid

from fastapi import APIRouter, HTTPException, Query, Request, status
from sqlalchemy import select

from app import schemas as s
from app.api.public import LISTED_STATUSES
from app.core.deps import DB, CurrentUser, VerifiedCustomer, parse_uuid
from app.core.enums import (
    AccountStatus,
    ActivityTone,
    DisputeOutcome,
    DisputeStatus,
    NotificationKind,
    PaymentStatus,
    QuoteStatus,
    RequestStatus,
    ReviewStatus,
    UserRole,
)
from app.core.ratelimit import limiter
from app.core.security import as_utc, aware, utcnow
from app.models import (
    Conversation,
    Dispute,
    Message,
    Organization,
    RepairRequest,
    RequestPhoto,
    RequestUpdate,
    Review,
    ServiceCategory,
    TechnicianProfile,
    TechnicianService,
    User,
    WorkSample,
)
from app.services import currency, handover
from app.services.businesses import owned_organization_id, request_links
from app.services.core import (
    cents,
    dollars,
    latest_dispute,
    log_activity,
    notify,
    notify_admins,
    recalculate_rating,
    redo_due,
    request_out,
    requests_out,
    review_out,
    with_unique_number,
)
from app.services.media import MediaUploadError, parse_photo, store_request_photo
from app.services.pricing import items_out, total_and_items
from app.services.referrals import reward_first_repair
from app.services.reminders import format_when, is_urgent, request_details
from app.services.review_checks import reason_to_hold
from app.services.samples import ensure_bookable
from app.services.settlement import close_request, has_payment
from app.services.stats import refresh_technician_stats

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
FINISHED = (RequestStatus.COMPLETED, RequestStatus.CANCELLED, RequestStatus.DECLINED)
QUOTABLE = (RequestStatus.PENDING, RequestStatus.ACCEPTED, RequestStatus.IN_PROGRESS)
CHOOSABLE = (RequestStatus.PENDING, RequestStatus.ACCEPTED)
MAX_PHOTOS = 8
STATUS_STEP = {RequestStatus.ACCEPTED: 1, RequestStatus.IN_PROGRESS: 2, RequestStatus.COMPLETED: 5}
STATUS_TEXT = {
    RequestStatus.ACCEPTED: "accepted your request",
    RequestStatus.DECLINED: "declined your request",
    RequestStatus.IN_PROGRESS: "started working on your repair",
    RequestStatus.COMPLETED: "marked your repair as complete",
    RequestStatus.CANCELLED: "cancelled the request",
}


def load_request(db: DB, request_id: str, user: User, *, lock: bool = False) -> RepairRequest:
    """The request, if this user may see it. Pass lock=True before changing it: simultaneous changes
    (accept and cancel, two payments, two choices) then happen one after the other."""
    req = db.get(RepairRequest, parse_uuid(request_id, "Request"))
    if req is None or not can_view(req, user):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Request not found")
    if lock:
        # A quote group is locked together, always in the same order, so two choices can't deadlock.
        same = RepairRequest.group_id == req.group_id if req.group_id else RepairRequest.id == req.id
        db.scalars(
            select(RepairRequest)
            .where(same)
            .order_by(RepairRequest.id)
            .with_for_update(of=RepairRequest)
            .execution_options(populate_existing=True)
        ).all()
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


def _bookable_technician(db: DB, slug: str) -> TechnicianProfile:
    tech = db.scalar(select(TechnicianProfile).where(TechnicianProfile.slug == slug))
    if tech is None or tech.verification_status not in LISTED_STATUSES or tech.user.status != AccountStatus.ACTIVE:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Technician not found")
    ensure_bookable(tech.user)
    return tech


def _open_request(
    db: DB,
    user: User,
    tech: TechnicianProfile,
    *,
    service: TechnicianService | None,
    service_name: str,
    category: str,
    data: s.RequestCreateIn | s.RequestGroupIn,
    group_size: int = 1,
    group_id: uuid.UUID | None = None,
) -> RepairRequest:
    """Create one request with its first update, conversation and notification (no commit)."""
    device_id, organization_id = request_links(db, user, data.device_id, data.for_business)
    req = with_unique_number(
        db,
        RepairRequest,
        lambda n: RepairRequest(
            number=n,
            customer_id=user.id,
            technician_id=tech.id,
            service_id=service.id if service else None,
            service_name=service_name,
            category_slug=category,
            device=data.device,
            issue=data.issue,
            service_mode=data.service_mode,
            location=data.location or user.city or tech.user.city or "",
            preferred_at=as_utc(data.preferred_at),
            contact_name=data.contact_name,
            contact=data.contact,
            estimate_cents=service.price_cents if service else 0,
            group_id=group_id,
            device_id=device_id,
            organization_id=organization_id,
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
    comparing = f" {user.first_name} is comparing quotes from {group_size} technicians: reply with yours soon." if group_size > 1 else ""
    notify(
        db,
        tech.user_id,
        NotificationKind.REQUEST,
        f"Urgent request from {user.name}" if urgent else f"New request from {user.name}",
        (
            f"{user.first_name} needs a {req.service_name} for their {req.device} by {format_when(req.preferred_at)}. "
            "Accept or decline it soon."
            if urgent and req.preferred_at
            else f"{req.device} · {req.service_name}."
        )
        + comparing,
        "/technician/dashboard?section=jobs",
        email=urgent,
        details=request_details(req) if urgent else (),
    )
    return req


@router.post("", response_model=s.RequestOut, status_code=status.HTTP_201_CREATED)
@limiter.limit("20/hour")
def create_request(request: Request, data: s.RequestCreateIn, user: VerifiedCustomer, db: DB):
    tech = _bookable_technician(db, data.technician_id)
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
    req = _open_request(
        db, user, tech, service=service, service_name=service.name if service else data.service_name, category=category, data=data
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


@router.post("/compare", response_model=list[s.RequestOut], status_code=status.HTTP_201_CREATED)
@limiter.limit("10/hour")
def compare_quotes(request: Request, data: s.RequestGroupIn, user: VerifiedCustomer, db: DB):
    """Send one repair to up to three technicians; each can reply with a quote, and the customer
    picks one (the others are then closed)."""
    slugs = list(dict.fromkeys(data.technician_ids))
    category = db.scalar(select(ServiceCategory).where(ServiceCategory.slug == data.category, ServiceCategory.is_active))
    if category is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Choose a repair category")
    if data.preferred_at is not None and aware(data.preferred_at) < utcnow():
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Preferred time must be in the future")
    techs = [_bookable_technician(db, slug) for slug in slugs]
    for tech in techs:
        if data.service_mode.value not in (tech.service_modes or []):
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT, f"{tech.user.name} does not offer {data.service_mode.value.lower()} repairs"
            )
    group_id = uuid.uuid4() if len(techs) > 1 else None
    reqs = [
        _open_request(
            db,
            user,
            tech,
            service=None,
            service_name=f"{category.short_name} repair",
            category=category.slug,
            data=data,
            group_size=len(techs),
            group_id=group_id,
        )
        for tech in techs
    ]
    names = ", ".join(t.user.name for t in techs)
    log_activity(db, "request.compare", "Quotes requested", f"{user.name} asked {names} for quotes.", ActivityTone.BRAND, user.id)
    db.commit()
    return requests_out(db, reqs, user)


def _close_siblings(db: DB, req: RepairRequest, user: User) -> None:
    """The customer picked `req`: close the other open requests of its group (no commit)."""
    if req.group_id is None:
        return
    siblings = db.scalars(
        select(RepairRequest).where(
            RepairRequest.group_id == req.group_id,
            RepairRequest.id != req.id,
            RepairRequest.status.in_(CHOOSABLE),
        )
    ).unique()
    now = utcnow()
    for other in siblings:
        other.status = RequestStatus.CANCELLED
        other.cancelled_at = now
        close_request(db, other)
        if other.quote_status == QuoteStatus.PENDING:
            other.quote_status = QuoteStatus.EXPIRED
        db.add(
            RequestUpdate(
                request_id=other.id,
                author_id=user.id,
                status=RequestStatus.CANCELLED,
                text=f"{user.first_name} chose another technician for this repair.",
            )
        )
        notify(
            db,
            other.technician.user_id,
            NotificationKind.REQUEST,
            f"{user.first_name} chose another technician",
            f"{other.code} · {other.device}. Thanks for replying: quick quotes win more jobs.",
            "/technician/dashboard?section=jobs",
        )


@router.post("/{request_id}/choose", response_model=s.RequestOut)
def choose_technician(request_id: str, user: VerifiedCustomer, db: DB):
    """Pick this technician from a group of quote requests; the others are closed."""
    req = load_request(db, request_id, user, lock=True)
    if req.customer_id != user.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Request not found")
    others_open = req.group_id is not None and db.scalar(
        select(RepairRequest.id).where(
            RepairRequest.group_id == req.group_id, RepairRequest.id != req.id, RepairRequest.status.in_(CHOOSABLE)
        )
    )
    if not others_open or req.status not in CHOOSABLE:
        raise HTTPException(status.HTTP_409_CONFLICT, "This request is not waiting for your choice")
    _close_siblings(db, req, user)
    db.add(RequestUpdate(request_id=req.id, author_id=user.id, text=f"You chose {req.technician.user.first_name} for this repair."))
    notify(
        db,
        req.technician.user_id,
        NotificationKind.REQUEST,
        f"{user.first_name} chose you for {req.code}",
        f"{req.device} · {req.service_name}",
        "/technician/dashboard?section=jobs",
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
    req = load_request(db, request_id, user, lock=True)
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
            req.price_items = []
    elif data.status == RequestStatus.COMPLETED:
        req.completed_at = now
        if req.warranty_days is None:  # a warranty promised in an accepted offer is kept
            req.warranty_days = req.technician.warranty_days
        req.technician.completed_jobs += 1
    elif data.status == RequestStatus.CANCELLED:
        req.cancelled_at = now
    if data.status in (RequestStatus.CANCELLED, RequestStatus.DECLINED):
        close_request(db, req)
    if data.status in FINISHED and req.quote_status == QuoteStatus.PENDING:
        req.quote_status = QuoteStatus.EXPIRED

    actor = "You" if is_customer else user.name
    text = data.note or f"{actor} {STATUS_TEXT[data.status]}."
    db.add(RequestUpdate(request_id=req.id, author_id=user.id, text=text, status=data.status))
    if is_tech:
        db.flush()
        refresh_technician_stats(db, req.technician)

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
    req = load_request(db, request_id, user, lock=True)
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


def _photo_stage(db: DB, req: RepairRequest, stage: str) -> str:
    """Condition photos are evidence, so each kind is only accepted around its own handover."""
    if stage == handover.RETURNED and req.received_at is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "Record that the device was received first")
    open_repair = req.status in (RequestStatus.ACCEPTED, RequestStatus.IN_PROGRESS)
    if stage == handover.RECEIVED and not open_repair and not redo_due(latest_dispute(db, req)):
        raise HTTPException(status.HTTP_409_CONFLICT, "Arrival photos can only be added while the repair is open")
    return stage


@router.post("/{request_id}/photos", response_model=s.RequestOut, status_code=status.HTTP_201_CREATED)
@limiter.limit("30/hour")
def add_photo(request: Request, request_id: str, data: s.RequestPhotoIn, user: CurrentUser, db: DB):
    """The customer or the technician adds a photo of the device (what's broken, then the repair)."""
    req = load_request(db, request_id, user, lock=True)
    is_customer = req.customer_id == user.id
    if not is_customer and req.technician.user_id != user.id:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only the customer and the technician can add photos")
    if req.status in (RequestStatus.CANCELLED, RequestStatus.DECLINED):
        raise HTTPException(status.HTTP_409_CONFLICT, "Photos can't be added to a closed request")
    if len(req.photos) >= MAX_PHOTOS:
        raise HTTPException(status.HTTP_409_CONFLICT, f"A request can have up to {MAX_PHOTOS} photos")
    photo = parse_photo(data.image)
    record = RequestPhoto(request_id=req.id, author_id=user.id, url="", stage=_photo_stage(db, req, data.stage))
    db.add(record)
    db.flush()
    try:
        record.url = store_request_photo(str(req.id), str(record.id), photo)
    except MediaUploadError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "We couldn't save the photo right now. Try again shortly.") from exc
    other = req.technician.user_id if is_customer else req.customer_id
    link = "/technician/dashboard?section=jobs" if is_customer else "/customer/dashboard?section=requests"
    title = f"{user.first_name} added a photo to {req.code}"
    notify(db, other, NotificationKind.REQUEST, title, f"{req.device} · {req.service_name}", link)
    db.commit()
    db.refresh(req)
    return request_out(db, req, user)


@router.delete("/{request_id}/photos/{photo_id}", response_model=s.RequestOut)
def delete_photo(request_id: str, photo_id: str, user: CurrentUser, db: DB):
    req = load_request(db, request_id, user)
    photo = db.get(RequestPhoto, parse_uuid(photo_id, "Photo"))
    if photo is None or photo.request_id != req.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Photo not found")
    if photo.author_id != user.id and user.role != UserRole.ADMIN:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "You can only remove your own photos")
    if photo.stage and req.received_at is not None and user.role != UserRole.ADMIN:
        raise HTTPException(status.HTTP_409_CONFLICT, "Condition photos stay with the repair as proof")
    db.delete(photo)
    db.commit()
    db.refresh(req)
    return request_out(db, req, user)


def _ensure_price_open(db: DB, req: RepairRequest) -> None:
    """Once paid, the price is fixed: otherwise the technician could be owed more than was collected."""
    if has_payment(db, req, PaymentStatus.SUCCEEDED, PaymentStatus.PENDING):
        raise HTTPException(status.HTTP_409_CONFLICT, "This repair is already being paid, so its price can't change")


@router.post("/{request_id}/quote", response_model=s.RequestOut)
def send_quote(request_id: str, data: s.QuoteIn, user: CurrentUser, db: DB):
    """The technician proposes a price. It replaces the job's price only once the customer accepts it."""
    req = load_request(db, request_id, user, lock=True)
    if req.technician.user_id != user.id:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only the assigned technician can send a quote")
    if req.status not in QUOTABLE:
        raise HTTPException(status.HTTP_409_CONFLICT, "Quotes can only be sent on open repairs")
    _ensure_price_open(db, req)
    req.quote_cents, req.quote_items = total_and_items(data.amount, data.items)
    req.quote_note = data.note.strip()
    req.quote_status = QuoteStatus.PENDING
    req.quote_sent_at = utcnow()
    req.quote_responded_at = None
    price = currency.money_label(req.quote_cents)
    db.add(RequestUpdate(request_id=req.id, author_id=user.id, text=f"{user.first_name} sent a quote: {price}."))
    db.flush()
    refresh_technician_stats(db, req.technician)
    notify(
        db,
        req.customer_id,
        NotificationKind.REQUEST,
        f"Quote from {user.first_name}: {price}",
        f"{req.device} · {req.service_name}. Accept or decline it in your dashboard.",
        "/customer/dashboard?section=requests",
        email=True,
        details=((("Price", price),) + ((("Note", req.quote_note),) if req.quote_note else ())),
    )
    db.commit()
    db.refresh(req)
    return request_out(db, req, user)


@router.post("/{request_id}/quote/respond", response_model=s.RequestOut)
def respond_to_quote(request_id: str, data: s.QuoteResponseIn, user: VerifiedCustomer, db: DB):
    req = load_request(db, request_id, user, lock=True)
    if req.customer_id != user.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Request not found")
    if req.quote_status != QuoteStatus.PENDING or req.quote_cents is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "There is no quote waiting for your answer")
    if req.status not in QUOTABLE:
        raise HTTPException(status.HTTP_409_CONFLICT, "This repair is no longer open")
    if data.accept:
        _ensure_price_open(db, req)
    price = currency.money_label(req.quote_cents)
    req.quote_status = QuoteStatus.ACCEPTED if data.accept else QuoteStatus.DECLINED
    req.quote_responded_at = utcnow()
    if data.accept:
        req.estimate_cents = req.quote_cents
        req.price_items = list(req.quote_items or [])
        _close_siblings(db, req, user)
    verb = "accepted" if data.accept else "declined"
    db.add(RequestUpdate(request_id=req.id, author_id=user.id, text=f"You {verb} the quote of {price}."))
    notify(
        db,
        req.technician.user_id,
        NotificationKind.REQUEST,
        f"{user.first_name} {verb} your quote",
        f"{req.code} · {req.device} · {price}",
        "/technician/dashboard?section=jobs",
    )
    db.commit()
    db.refresh(req)
    return request_out(db, req, user)


@router.get("/{request_id}/receipt", response_model=s.ReceiptOut)
def receipt(request_id: str, user: CurrentUser, db: DB):
    req = db.get(RepairRequest, parse_uuid(request_id, "Request"))
    # The owner of a business may also read the receipts of repairs its staff ordered.
    if req is None or not (can_view(req, user) or (req.organization_id and req.organization_id == owned_organization_id(db, user))):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Request not found")
    organization = db.get(Organization, req.organization_id) if req.organization_id else None
    if req.status != RequestStatus.COMPLETED or req.completed_at is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "A receipt is available once the repair is completed")
    tech = req.technician
    return s.ReceiptOut(
        number=req.receipt_number,
        request_code=req.code,
        issued_at=req.confirmed_at or req.completed_at,
        currency=currency.CURRENCY,
        amount=dollars(req.estimate_cents),
        service=req.service_name,
        device=req.device,
        mode=req.service_mode,
        location=req.location,
        customer_name=req.contact_name or req.customer.name,
        customer_email=req.customer.email,
        technician_name=tech.user.name,
        business_name=tech.business_name,
        technician_city=tech.user.city,
        accepted_at=req.accepted_at,
        completed_at=req.completed_at,
        confirmed_at=req.confirmed_at,
        warranty_days=req.warranty_days or 0,
        warranty_until=req.warranty_until,
        items=items_out(req.price_items),
        business_name_billed=organization.name if organization else None,
    )


@router.post("/{request_id}/confirm", response_model=s.RequestOut)
def confirm_completion(request_id: str, user: VerifiedCustomer, db: DB):
    """The customer confirms the repair is done. Only confirmed jobs reach the technician's balance."""
    req = load_request(db, request_id, user, lock=True)
    if req.customer_id != user.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Request not found")
    if req.status != RequestStatus.COMPLETED:
        raise HTTPException(status.HTTP_409_CONFLICT, "You can confirm a repair once the technician marks it complete")
    if db.scalar(select(Dispute.id).where(Dispute.request_id == req.id, Dispute.status == DisputeStatus.OPEN)):
        raise HTTPException(status.HTTP_409_CONFLICT, "Withdraw your problem report first, or wait for Koresha's decision")
    if req.confirmed_at is None:
        req.confirmed_at = utcnow()
        # Confirming also says that a free second repair turned out well.
        for redo in db.scalars(
            select(Dispute).where(Dispute.request_id == req.id, Dispute.outcome == DisputeOutcome.REDO, Dispute.redone_at.is_(None))
        ).unique():
            redo.redone_at = req.confirmed_at
        reward_first_repair(db, req)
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
    req = load_request(db, request_id, user, lock=True)
    if req.customer_id != user.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Request not found")
    if req.status != RequestStatus.COMPLETED:
        raise HTTPException(status.HTTP_409_CONFLICT, "You can review a repair once it is completed")
    if db.scalar(select(Review.id).where(Review.request_id == req.id)):
        raise HTTPException(status.HTTP_409_CONFLICT, "You already reviewed this repair")
    review = Review(
        request_id=req.id, customer_id=user.id, technician_id=req.technician_id, device=req.device, rating=data.rating, comment=data.comment
    )
    if reason := reason_to_hold(db, req):
        review.held, review.status, review.flag_reason = True, ReviewStatus.FLAGGED, reason
    db.add(review)
    db.flush()
    if review.held:
        notify_admins(
            db,
            NotificationKind.REVIEW,
            "A review needs checking",
            f"{user.name} about {req.technician.user.name}. {reason}.",
            "/admin/dashboard?section=moderation",
        )
        notify(
            db,
            user.id,
            NotificationKind.REVIEW,
            "Thank you, we're checking your review",
            "Koresha checks some reviews before publishing them, so everyone can trust the ratings.",
        )
        db.commit()
        db.refresh(review)
        return review_out(review)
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


# ------------------------------------------------------------------ handing the device over


@router.post("/{request_id}/handover", response_model=s.RequestOut)
@limiter.limit("30/hour")
def confirm_handover(request: Request, request_id: str, data: s.HandoverIn, user: CurrentUser, db: DB):
    """The technician types the code the customer shows them: first when receiving the device, then when
    giving it back. It proves they were together and records who has the device."""
    req = load_request(db, request_id, user, lock=True)
    if req.technician.user_id != user.id:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only the assigned technician can enter the code")
    stage = handover.next_stage(req, redo_due(latest_dispute(db, req)))
    if stage is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "There is no handover to confirm on this repair")
    if handover.is_locked(req):
        raise HTTPException(status.HTTP_409_CONFLICT, "Too many wrong codes. Ask the customer to create a new one.")
    if not handover.check_code(req, stage, data.code):
        left = handover.MAX_FAILURES - req.code_failures
        db.commit()  # keep the count of wrong tries
        hint = f"{left} {'try' if left == 1 else 'tries'} left" if left > 0 else "Ask the customer to create a new one"
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"That code isn't right. {hint}.")
    now = utcnow()
    if stage == handover.RECEIVED:
        req.received_at = now
        text, title = f"{user.first_name} received the {req.device}.", f"{user.first_name} has your {req.device}"
        detail = f"Received on {format_when(now)}. You'll get a second code for when you take it back."
    else:
        req.returned_at = now
        text, title = f"The {req.device} was returned to the customer.", f"You have your {req.device} back"
        detail = f"Returned on {format_when(now)}. If that isn't true, contact Koresha right away."
    db.add(RequestUpdate(request_id=req.id, author_id=user.id, text=text))
    notify(db, req.customer_id, NotificationKind.REQUEST, title, detail, "/customer/dashboard?section=requests")
    db.commit()
    db.refresh(req)
    return request_out(db, req, user)


@router.post("/{request_id}/handover/new-code", response_model=s.RequestOut)
@limiter.limit("10/hour")
def renew_handover_code(request: Request, request_id: str, user: VerifiedCustomer, db: DB):
    """Replace the code, for example after someone else saw it or after too many wrong tries."""
    req = load_request(db, request_id, user, lock=True)
    if handover.next_stage(req, redo_due(latest_dispute(db, req))) is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "There is no handover to confirm on this repair")
    handover.new_code(req)
    db.commit()
    db.refresh(req)
    return request_out(db, req, user)


# --------------------------------------------------------------------------- proof of work


def _work_sample(db: DB, req: RepairRequest) -> WorkSample | None:
    return db.scalar(select(WorkSample).where(WorkSample.request_id == req.id))


@router.post("/{request_id}/work-sample", response_model=s.RequestOut, status_code=status.HTTP_201_CREATED)
def propose_work_sample(request_id: str, data: s.WorkSampleIn, user: CurrentUser, db: DB):
    """The technician asks to show this repair on their profile. Nothing is public until the customer agrees."""
    req = load_request(db, request_id, user, lock=True)
    if req.technician.user_id != user.id:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only the assigned technician can do this")
    if req.status != RequestStatus.COMPLETED:
        raise HTTPException(status.HTTP_409_CONFLICT, "Finish the repair first")
    if _work_sample(db, req) is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, "You already asked about this repair")
    urls = {str(p.id): p.url for p in req.photos}
    before, after = urls.get(data.before_photo_id), urls.get(data.after_photo_id)
    if before is None or after is None or data.before_photo_id == data.after_photo_id:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Choose two different photos of this repair")
    db.add(WorkSample(request_id=req.id, technician_id=req.technician_id, before_url=before, after_url=after, caption=data.caption.strip()))
    notify(
        db,
        req.customer_id,
        NotificationKind.REQUEST,
        f"{user.first_name} would like to show your repair",
        f"May they publish the before and after photos of your {req.device}? Your name isn't shown.",
        "/customer/dashboard?section=requests",
    )
    db.commit()
    db.refresh(req)
    return request_out(db, req, user)


@router.post("/{request_id}/work-sample/answer", response_model=s.RequestOut)
def answer_work_sample(request_id: str, data: s.WorkSampleAnswerIn, user: VerifiedCustomer, db: DB):
    """The customer agrees or refuses, and may change their mind at any time."""
    req = load_request(db, request_id, user, lock=True)
    sample = _work_sample(db, req)
    if sample is None or req.customer_id != user.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Nothing to answer on this repair")
    if sample.status == "hidden":
        raise HTTPException(status.HTTP_409_CONFLICT, "Koresha removed these photos")
    agreed = data.agree and sample.status != "approved"
    sample.status = "approved" if data.agree else "declined"
    if agreed:
        notify(
            db,
            req.technician.user_id,
            NotificationKind.REQUEST,
            f"{user.first_name} agreed to show {req.code}",
            f"The photos of the {req.device} are now on your public profile.",
            "/technician/dashboard?section=jobs",
        )
    db.commit()
    db.refresh(req)
    return request_out(db, req, user)


@router.delete("/{request_id}/work-sample", response_model=s.RequestOut)
def remove_work_sample(request_id: str, user: CurrentUser, db: DB):
    """The technician takes it off their profile; an administrator hides it for good."""
    req = load_request(db, request_id, user, lock=True)
    sample = _work_sample(db, req)
    if sample is None or (user.role != UserRole.ADMIN and req.technician.user_id != user.id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "There are no published photos for this repair")
    if user.role == UserRole.ADMIN:
        sample.status = "hidden"
    elif sample.status in ("declined", "hidden"):
        # Deleting it would let the technician ask again after a refusal.
        raise HTTPException(status.HTTP_409_CONFLICT, "These photos aren't public")
    else:
        db.delete(sample)
    db.commit()
    db.refresh(req)
    return request_out(db, req, user)
