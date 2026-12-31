"""Post a problem once; nearby verified technicians send offers; the customer picks one."""

import uuid
from datetime import timedelta

from fastapi import APIRouter, HTTPException, Request, status
from sqlalchemy import func, select

from app import schemas as s
from app.api.requests import ensure_conversation
from app.core.config import get_settings
from app.core.deps import DB, CurrentTechnician, CurrentUser, VerifiedCustomer, VerifiedUser, parse_uuid
from app.core.enums import ActivityTone, NotificationKind, RequestStatus, UserRole
from app.core.ratelimit import limiter
from app.core.security import as_utc, aware, utcnow
from app.models import JobOffer, JobPost, Message, RepairRequest, RequestPhoto, RequestUpdate, ServiceCategory, TechnicianProfile, User
from app.services import job_posts as rules
from app.services.businesses import request_links
from app.services.core import dollars, log_activity, money_label, notify, with_unique_number
from app.services.media import MediaUploadError, parse_photo, store_request_photo
from app.services.pricing import items_out, total_and_items
from app.services.trust import trust_of

router = APIRouter(prefix="/job-posts", tags=["posted problems"])

MAX_OPEN = 5
MAX_PHOTOS = 4
CUSTOMER_LINK = "/customer/dashboard?section=posts"


def _load(db: DB, post_id: str, *, lock: bool = False) -> JobPost:
    stmt = select(JobPost).where(JobPost.id == parse_uuid(post_id, "Post"))
    if lock:  # offers, a choice and a cancellation happen one after the other
        stmt = stmt.with_for_update(of=JobPost).execution_options(populate_existing=True)
    post = db.scalars(stmt).unique().one_or_none()
    if post is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Post not found")
    return post


def _own(db: DB, post_id: str, user: User, *, lock: bool = True) -> JobPost:
    post = _load(db, post_id, lock=lock)
    if post.customer_id != user.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Post not found")
    return post


def _ensure_open(post: JobPost) -> None:
    if post.status != rules.OPEN or aware(post.expires_at) <= utcnow():
        raise HTTPException(status.HTTP_409_CONFLICT, "This post is closed")


def _offer_out(offer: JobOffer, post: JobPost) -> s.JobOfferOut:
    tech = offer.technician
    return s.JobOfferOut(
        id=str(offer.id),
        technician_id=tech.slug,
        technician_name=tech.user.name,
        technician_avatar=tech.user.avatar_url,
        rating=float(tech.rating_average or 0),
        review_count=tech.review_count,
        completed_jobs=tech.completed_jobs,
        trust_level=trust_of(tech).level,
        distance_km=rules.distance_to(tech, post),
        amount=dollars(offer.amount_cents),
        items=items_out(offer.items),
        message=offer.message,
        ready_in=offer.ready_in,
        warranty_days=offer.warranty_days,
        status=offer.status,
        created_at=offer.created_at,
    )


def _posts_out(db: DB, posts: list[JobPost], viewer: User, tech: TechnicianProfile | None = None) -> list[s.JobPostOut]:
    ids = [p.id for p in posts]
    repairs = dict(db.execute(select(RepairRequest.post_id, RepairRequest.id).where(RepairRequest.post_id.in_(ids))).all()) if ids else {}
    out = []
    for post in posts:
        owner = post.customer_id == viewer.id or viewer.role == UserRole.ADMIN
        visible = [o for o in post.offers if owner or (tech is not None and o.technician_id == tech.id)]
        won = any(o.status == rules.CHOSEN for o in visible)
        out.append(
            s.JobPostOut(
                id=str(post.id),
                code=post.code,
                category=post.category_slug,
                device=post.device,
                issue=post.issue,
                service_mode=post.service_mode,
                area=post.area,
                preferred_at=post.preferred_at,
                photos=[s.JobPostPhotoOut(**p) for p in post.photos or []],
                status=rules.EXPIRED if post.status == rules.OPEN and aware(post.expires_at) <= utcnow() else post.status,
                expires_at=post.expires_at,
                created_at=post.created_at,
                customer_name=post.customer.name if owner else post.customer.first_name,
                offer_count=len(post.offers),
                offers=[_offer_out(o, post) for o in visible],
                distance_km=rules.distance_to(tech, post) if tech else None,
                request_id=str(repairs[post.id]) if post.id in repairs and (owner or won) else None,
            )
        )
    return out


def _tech_of(db: DB, user: User) -> TechnicianProfile | None:
    return db.scalar(select(TechnicianProfile).where(TechnicianProfile.user_id == user.id)) if user.role == UserRole.TECHNICIAN else None


@router.post("", response_model=s.JobPostOut, status_code=status.HTTP_201_CREATED)
@limiter.limit("10/hour")
def create_post(request: Request, data: s.JobPostIn, user: VerifiedCustomer, db: DB):
    if db.scalar(select(ServiceCategory.id).where(ServiceCategory.slug == data.category, ServiceCategory.is_active)) is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Choose a repair category")
    if data.preferred_at is not None and aware(data.preferred_at) < utcnow():
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Preferred time must be in the future")
    if (data.latitude is None) != (data.longitude is None):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Send both latitude and longitude, or neither")
    db.scalar(select(User.id).where(User.id == user.id).with_for_update())  # two posts at once can't both pass the limit
    now = utcnow()
    still_open = db.scalar(
        select(func.count(JobPost.id)).where(JobPost.customer_id == user.id, JobPost.status == rules.OPEN, JobPost.expires_at > now)
    )
    if (still_open or 0) >= MAX_OPEN:
        raise HTTPException(status.HTTP_409_CONFLICT, f"You can have {MAX_OPEN} open posts. Choose an offer or close one first.")
    device_id, organization_id = request_links(db, user, data.device_id, data.for_business)
    post = with_unique_number(
        db,
        JobPost,
        lambda n: JobPost(
            number=n,
            customer_id=user.id,
            category_slug=data.category,
            device=data.device,
            issue=data.issue.strip(),
            service_mode=data.service_mode,
            area=data.area,
            latitude=data.latitude,
            longitude=data.longitude,
            preferred_at=as_utc(data.preferred_at),
            contact_name=data.contact_name,
            contact=data.contact,
            expires_at=now + timedelta(days=get_settings().job_post_days),
            device_id=device_id,
            organization_id=organization_id,
        ),
    )
    told = rules.tell_technicians(db, post)
    log_activity(db, "post.created", "Problem posted", f"{post.code}: {post.device}; {told} technicians told.", ActivityTone.BRAND, user.id)
    db.commit()
    db.refresh(post)
    return _posts_out(db, [post], user)[0]


@router.get("", response_model=list[s.JobPostOut])
def list_posts(user: CurrentUser, db: DB):
    """A customer's own posts; for a technician, the open jobs they can take, then the ones they answered."""
    if user.role == UserRole.CUSTOMER:
        posts = db.scalars(select(JobPost).where(JobPost.customer_id == user.id).order_by(JobPost.created_at.desc()).limit(50))
        return _posts_out(db, list(posts.unique()), user)
    if user.role == UserRole.ADMIN:
        return _posts_out(db, list(db.scalars(select(JobPost).order_by(JobPost.created_at.desc()).limit(200)).unique()), user)
    tech = _tech_of(db, user)
    if tech is None:
        return []
    answered = select(JobOffer.post_id).where(JobOffer.technician_id == tech.id)
    mine = list(db.scalars(select(JobPost).where(JobPost.id.in_(answered)).order_by(JobPost.created_at.desc()).limit(50)).unique())
    available: list[JobPost] = []
    if rules.can_offer(tech):
        fresh = select(JobPost).where(JobPost.status == rules.OPEN, JobPost.expires_at > utcnow(), JobPost.id.not_in(answered))
        rows = db.scalars(fresh.order_by(JobPost.created_at.desc()).limit(300)).unique()
        available = [p for p in rows if rules.fits(tech, p) and len(p.offers) < rules.MAX_OFFERS][:50]
    return _posts_out(db, available + mine, user, tech)


@router.get("/{post_id}", response_model=s.JobPostOut)
def get_post(post_id: str, user: CurrentUser, db: DB):
    post, tech = _load(db, post_id), _tech_of(db, user)
    allowed = post.customer_id == user.id or user.role == UserRole.ADMIN
    if tech is not None:
        answered = any(o.technician_id == tech.id for o in post.offers)
        allowed = answered or (post.status == rules.OPEN and rules.can_offer(tech) and rules.fits(tech, post))
    if not allowed:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Post not found")
    return _posts_out(db, [post], user, tech)[0]


@router.post("/{post_id}/photos", response_model=s.JobPostOut, status_code=status.HTTP_201_CREATED)
@limiter.limit("30/hour")
def add_post_photo(request: Request, post_id: str, data: s.PhotoIn, user: VerifiedCustomer, db: DB):
    post = _own(db, post_id, user)
    _ensure_open(post)
    if len(post.photos or []) >= MAX_PHOTOS:
        raise HTTPException(status.HTTP_409_CONFLICT, f"A post can have up to {MAX_PHOTOS} photos")
    photo, photo_id = parse_photo(data.image), str(uuid.uuid4())
    try:
        url = store_request_photo(f"post-{post.id}", photo_id, photo)
    except MediaUploadError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "We couldn't save the photo right now. Try again shortly.") from exc
    post.photos = [*(post.photos or []), {"id": photo_id, "url": url}]
    db.commit()
    db.refresh(post)
    return _posts_out(db, [post], user)[0]


@router.post("/{post_id}/cancel", response_model=s.JobPostOut)
def cancel_post(post_id: str, user: VerifiedCustomer, db: DB):
    post = _own(db, post_id, user)
    _ensure_open(post)
    told = [o for o in post.offers if o.status == rules.PENDING]
    post.status = rules.CANCELLED
    rules.close_offers(post)
    for offer in told:
        notify(
            db,
            offer.technician.user_id,
            NotificationKind.REQUEST,
            f"{post.code} was closed",
            f"{user.first_name} no longer needs offers for the {post.device}.",
            "/technician/dashboard?section=find",
        )
    db.commit()
    db.refresh(post)
    return _posts_out(db, [post], user)[0]


@router.put("/{post_id}/offer", response_model=s.JobPostOut)
@limiter.limit("60/hour")
def send_offer(request: Request, post_id: str, data: s.JobOfferIn, user: VerifiedUser, tech: CurrentTechnician, db: DB):
    """Send an offer, or change one that is still waiting."""
    if not rules.can_offer(tech):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only verified technicians can send offers. Finish your verification first.")
    post = _load(db, post_id, lock=True)
    mine = next((o for o in post.offers if o.technician_id == tech.id), None)
    if mine is None and not rules.fits(tech, post):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Post not found")
    _ensure_open(post)
    amount, items = total_and_items(data.amount, data.items)
    first = mine is None
    if mine is None:
        if len(post.offers) >= rules.MAX_OFFERS:
            raise HTTPException(status.HTTP_409_CONFLICT, "This customer already has enough offers")
        mine = JobOffer(post_id=post.id, technician_id=tech.id, amount_cents=amount, warranty_days=data.warranty_days)
        db.add(mine)
    mine.amount_cents, mine.items = amount, items
    mine.message, mine.ready_in, mine.warranty_days = data.message.strip(), data.ready_in.strip(), data.warranty_days
    notify(
        db,
        post.customer_id,
        NotificationKind.REQUEST,
        f"{user.first_name} {'offers' if first else 'changed their offer to'} {money_label(amount)}",
        f"For your {post.device} ({post.code}). Compare the offers and choose one.",
        CUSTOMER_LINK,
        email=first and len(post.offers) == 0,  # one email per post, for the first offer
    )
    db.commit()
    db.refresh(post)
    return _posts_out(db, [post], user, tech)[0]


@router.delete("/{post_id}/offer", response_model=s.Ok)
def withdraw_offer(post_id: str, tech: CurrentTechnician, db: DB):
    post = _load(db, post_id, lock=True)
    mine = next((o for o in post.offers if o.technician_id == tech.id), None)
    if mine is None or mine.status != rules.PENDING:
        raise HTTPException(status.HTTP_409_CONFLICT, "You have no offer waiting on this post")
    post.offers.remove(mine)
    db.commit()
    return s.Ok(message="Offer withdrawn")


@router.post("/{post_id}/offers/{offer_id}/choose", response_model=s.JobPostOut)
def choose_offer(post_id: str, offer_id: str, user: VerifiedCustomer, db: DB):
    """Accept an offer: it becomes an accepted repair at that price and warranty; the others are told."""
    post = _own(db, post_id, user)
    _ensure_open(post)
    offer = next((o for o in post.offers if o.id == parse_uuid(offer_id, "Offer")), None)
    if offer is None or offer.status != rules.PENDING:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Offer not found")
    tech = offer.technician
    if not rules.can_offer(tech):
        raise HTTPException(status.HTTP_409_CONFLICT, "This technician isn't available any more. Please choose another offer.")
    now = utcnow()
    category = db.scalar(select(ServiceCategory).where(ServiceCategory.slug == post.category_slug))
    req = with_unique_number(
        db,
        RepairRequest,
        lambda n: RepairRequest(
            number=n,
            customer_id=user.id,
            technician_id=tech.id,
            service_name=f"{category.short_name if category else 'Device'} repair",
            category_slug=post.category_slug,
            device=post.device,
            issue=post.issue,
            service_mode=post.service_mode,
            location=post.area,
            preferred_at=post.preferred_at,
            contact_name=post.contact_name,
            contact=post.contact,
            estimate_cents=offer.amount_cents,
            price_items=list(offer.items or []),
            warranty_days=offer.warranty_days,
            status=RequestStatus.ACCEPTED,
            step=1,
            accepted_at=now,
            post_id=post.id,
            device_id=post.device_id,
            organization_id=post.organization_id,
        ),
    )
    price = money_label(offer.amount_cents)
    db.add(
        RequestUpdate(
            request_id=req.id,
            author_id=user.id,
            status=RequestStatus.ACCEPTED,
            text=f"You chose {tech.user.first_name}'s offer of {price}.",
        )
    )
    for photo in post.photos or []:
        db.add(RequestPhoto(request_id=req.id, author_id=user.id, url=photo["url"]))
    conversation = ensure_conversation(db, req)
    greeting = f"Hi {tech.user.first_name}, I chose your offer of {price} for my {post.device}. {post.issue}"
    db.add(Message(conversation_id=conversation.id, sender_id=user.id, body=greeting[:5000]))
    if offer.message:
        db.add(Message(conversation_id=conversation.id, sender_id=tech.user_id, body=offer.message, created_at=offer.created_at))
    conversation.last_message_at = now
    offer.status = rules.CHOSEN
    post.status = rules.FILLED
    others = [o for o in post.offers if o.status == rules.PENDING]
    rules.close_offers(post)
    notify(
        db,
        tech.user_id,
        NotificationKind.REQUEST,
        f"{user.first_name} chose your offer",
        f"{req.code} · {post.device} · {price}. Their contact details are in your jobs.",
        "/technician/dashboard?section=jobs",
        email=True,
    )
    for other in others:
        notify(
            db,
            other.technician.user_id,
            NotificationKind.REQUEST,
            f"{user.first_name} chose another technician",
            f"{post.code} · {post.device}. Thanks for your offer.",
            "/technician/dashboard?section=find",
        )
    log_activity(
        db, "post.filled", "Offer chosen", f"{post.code} became {req.code} with {tech.user.name} ({price}).", ActivityTone.GREEN, user.id
    )
    db.commit()
    db.refresh(post)
    return _posts_out(db, [post], user)[0]
