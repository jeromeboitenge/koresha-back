"""Appointments, messaging, notifications, saved technicians, reviews and reports."""

from datetime import timedelta

from fastapi import APIRouter, HTTPException, Query, Request, status
from sqlalchemy import func, or_, select, update
from sqlalchemy.orm import selectinload

from app import schemas as s
from app.api.public import LISTED_STATUSES
from app.api.requests import ensure_conversation, load_request
from app.core.deps import DB, CurrentUser, CustomerUser, VerifiedUser, parse_uuid, support_viewer
from app.core.enums import (
    AccountStatus,
    ActivityTone,
    AppointmentStatus,
    NotificationKind,
    RequestStatus,
    ReviewStatus,
    UserRole,
)
from app.core.ratelimit import limiter
from app.core.security import as_utc, aware, utcnow
from app.models import (
    Appointment,
    Conversation,
    Message,
    Notification,
    RepairRequest,
    Report,
    Review,
    SavedTechnician,
    TechnicianProfile,
    User,
)
from app.services import presence
from app.services.core import (
    is_online,
    log_activity,
    notify,
    notify_admins,
    review_out,
    technician_card,
)
from app.services.media import MediaUploadError, parse_photo, store_review_photo
from app.services.reminders import appointment_details, format_when, is_urgent
from app.services.samples import ensure_bookable
from app.services.scams import warning_for

router = APIRouter(tags=["engagement"])


# ------------------------------------------------------------------ appointments


def _appointment_out(appt: Appointment, viewer: User) -> s.AppointmentOut:
    req = appt.request
    other = req.technician.user if viewer.id == req.customer_id else req.customer
    return s.AppointmentOut(
        id=str(appt.id),
        request_id=str(req.id),
        request_code=req.code,
        title=appt.title,
        with_name=other.name,
        with_avatar=other.avatar_url,
        with_initials=other.initials,
        starts_at=appt.starts_at,
        duration_minutes=appt.duration_minutes,
        location=appt.location,
        mode=appt.mode,
        status=appt.status,
    )


def _check_slot(db: DB, req: RepairRequest, starts_at, duration: int, exclude=None) -> None:
    # One booking at a time per technician, so two people can't take the same slot.
    db.scalar(select(TechnicianProfile.id).where(TechnicianProfile.id == req.technician_id).with_for_update())
    if aware(starts_at) < utcnow() - timedelta(minutes=5):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Appointments must be in the future")
    end = aware(starts_at) + timedelta(minutes=duration)
    stmt = (
        select(Appointment)
        .join(RepairRequest, RepairRequest.id == Appointment.request_id)
        .where(
            RepairRequest.technician_id == req.technician_id,
            Appointment.status == AppointmentStatus.SCHEDULED,
            Appointment.starts_at < end,
            Appointment.starts_at > aware(starts_at) - timedelta(minutes=s.MAX_APPOINTMENT_MINUTES),
        )
    )
    for other in db.scalars(stmt).unique():
        if other.id == exclude:
            continue
        if aware(other.starts_at) + timedelta(minutes=other.duration_minutes) > aware(starts_at):
            raise HTTPException(status.HTTP_409_CONFLICT, "The technician is already booked at that time")


@router.get("/appointments", response_model=list[s.AppointmentOut])
def list_appointments(user: CurrentUser, db: DB):
    stmt = select(Appointment).join(RepairRequest, RepairRequest.id == Appointment.request_id).order_by(Appointment.starts_at)
    if user.role == UserRole.CUSTOMER:
        stmt = stmt.where(RepairRequest.customer_id == user.id)
    elif user.role == UserRole.TECHNICIAN:
        stmt = stmt.join(TechnicianProfile, TechnicianProfile.id == RepairRequest.technician_id).where(TechnicianProfile.user_id == user.id)
    return [_appointment_out(a, user) for a in db.scalars(stmt).unique().all()]


@router.post("/requests/{request_id}/appointments", response_model=s.AppointmentOut, status_code=status.HTTP_201_CREATED)
def create_appointment(request_id: str, data: s.AppointmentCreateIn, user: VerifiedUser, db: DB):
    req = load_request(db, request_id, user, lock=True)
    if user.role == UserRole.ADMIN:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only the customer or technician can book appointments")
    if req.status not in (RequestStatus.ACCEPTED, RequestStatus.IN_PROGRESS):
        raise HTTPException(status.HTTP_409_CONFLICT, "Appointments can be booked once the technician accepts the request")
    _check_slot(db, req, data.starts_at, data.duration_minutes)
    appt = Appointment(
        request_id=req.id,
        title=data.title,
        starts_at=as_utc(data.starts_at),
        duration_minutes=data.duration_minutes,
        location=data.location,
        mode=data.mode or req.service_mode,
        created_by_id=user.id,
    )
    db.add(appt)
    db.flush()
    other_id = req.customer_id if user.id != req.customer_id else req.technician.user_id
    link = "/customer/dashboard?section=appointments" if other_id == req.customer_id else "/technician/dashboard?section=schedule"
    urgent = is_urgent(data.starts_at)
    notify(
        db,
        other_id,
        NotificationKind.APPOINTMENT,
        "New appointment",
        f"{user.name} booked {data.title} for {format_when(data.starts_at)}.",
        link,
        email=urgent,
        details=appointment_details(appt) if urgent else (),
    )
    if urgent:
        appt.reminder_sent_at = utcnow()  # this email doubles as the 24-hour reminder
    db.commit()
    db.refresh(appt)
    return _appointment_out(appt, user)


@router.patch("/appointments/{appointment_id}", response_model=s.AppointmentOut)
def update_appointment(appointment_id: str, data: s.AppointmentUpdateIn, user: CurrentUser, db: DB):
    appt = db.get(Appointment, parse_uuid(appointment_id, "Appointment"))
    if appt is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Appointment not found")
    req = load_request(db, str(appt.request_id), user, lock=True)
    db.refresh(appt, ["status", "starts_at", "duration_minutes", "reminder_sent_at"])
    if appt.status != AppointmentStatus.SCHEDULED:
        raise HTTPException(status.HTTP_409_CONFLICT, "Only scheduled appointments can be changed")
    is_tech = req.technician.user_id == user.id
    if data.status == AppointmentStatus.COMPLETED and not is_tech:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only the technician can complete an appointment")
    was_urgent = is_urgent(appt.starts_at)
    if data.starts_at is not None or data.duration_minutes is not None:
        starts = data.starts_at or appt.starts_at
        duration = data.duration_minutes or appt.duration_minutes
        _check_slot(db, req, starts, duration, exclude=appt.id)
        if data.starts_at is not None and aware(data.starts_at) != aware(appt.starts_at):
            appt.reminder_sent_at = None  # new time, new reminder
        appt.starts_at, appt.duration_minutes = as_utc(starts), duration
        change = f"rescheduled to {format_when(starts)}"
    else:
        change = ""
    if data.status is not None:
        appt.status = data.status
        change = data.status.value
        if data.status == AppointmentStatus.CANCELLED and is_tech and was_urgent:
            appt.late_cancel_by_technician = True  # counts against reliability
    if not change:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Nothing to update")
    other_id = req.customer_id if is_tech else req.technician.user_id
    link = "/customer/dashboard?section=appointments" if is_tech else "/technician/dashboard?section=schedule"
    # Email only changes that matter within the next 24 hours: a cancellation of a near appointment,
    # or a (re)scheduled time that is now near. Completions are in-app only.
    cancelled_soon = appt.status == AppointmentStatus.CANCELLED and was_urgent
    scheduled_soon = appt.status == AppointmentStatus.SCHEDULED and is_urgent(appt.starts_at) and appt.reminder_sent_at is None
    urgent = cancelled_soon or scheduled_soon
    notify(
        db,
        other_id,
        NotificationKind.APPOINTMENT,
        f"Appointment {change.split(' ')[0]}",
        f"{user.name}: {appt.title} {change}.",
        link,
        email=urgent,
        details=appointment_details(appt) if urgent else (),
    )
    if scheduled_soon:
        appt.reminder_sent_at = utcnow()
    db.commit()
    db.refresh(appt)
    return _appointment_out(appt, user)


# --------------------------------------------------------------------- messaging


def _conversation_for(db: DB, conversation_id: str, user: User) -> Conversation:
    conv = db.get(Conversation, parse_uuid(conversation_id, "Conversation"))
    if conv is None or user.id not in (conv.customer_id, conv.technician_user_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Conversation not found")
    return conv


def _conversation_summaries(db: DB, convs: list[Conversation], user: User) -> list[s.ConversationOut]:
    """Unread counts and last messages for many conversations in two queries, not two per row."""
    ids = [c.id for c in convs]
    if not ids:
        return []
    unread = dict(
        db.execute(
            select(Message.conversation_id, func.count(Message.id))
            .where(Message.conversation_id.in_(ids), Message.sender_id != user.id, Message.read_at.is_(None))
            .group_by(Message.conversation_id)
        ).all()
    )
    latest = (
        select(Message.conversation_id, func.max(Message.created_at).label("at"))
        .where(Message.conversation_id.in_(ids))
        .group_by(Message.conversation_id)
        .subquery()
    )
    last = dict(
        db.execute(
            select(Message.conversation_id, Message.body).join(
                latest, (Message.conversation_id == latest.c.conversation_id) & (Message.created_at == latest.c.at)
            )
        ).all()
    )
    return [_conversation_out(c, user, unread.get(c.id, 0), last.get(c.id)) for c in convs]


def _conversation_out(conv: Conversation, user: User, unread: int, last: str | None) -> s.ConversationOut:
    other = conv.technician_user if user.id == conv.customer_id else conv.customer
    subtitle = (
        f"{conv.request.device} · {conv.request.code}"
        if conv.request
        else ("Technician" if other.role == UserRole.TECHNICIAN else "Customer")
    )
    return s.ConversationOut(
        id=str(conv.id),
        name=other.name,
        avatar=other.avatar_url,
        initials=other.initials,
        subtitle=subtitle,
        online=is_online(other),
        unread=unread or 0,
        last_message_at=conv.last_message_at,
        request_id=str(conv.request_id) if conv.request_id else None,
        request_code=conv.request.code if conv.request else None,
        last_message=last,
    )


@router.get("/conversations", response_model=list[s.ConversationOut])
def list_conversations(user: CurrentUser, db: DB):
    rows = (
        db.scalars(
            select(Conversation)
            .where(or_(Conversation.customer_id == user.id, Conversation.technician_user_id == user.id))
            .order_by(Conversation.last_message_at.desc())
        )
        .unique()
        .all()
    )
    return _conversation_summaries(db, list(rows), user)


@router.post("/conversations", response_model=s.ConversationOut)
@limiter.limit("30/hour")
def start_conversation(request: Request, data: s.ConversationStartIn, user: VerifiedUser, db: DB):
    if data.request_id:
        req = load_request(db, data.request_id, user)
        if user.role == UserRole.ADMIN:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Administrators cannot join repair conversations")
        conv = ensure_conversation(db, req)
    elif data.technician_id and user.role == UserRole.CUSTOMER:
        tech = db.scalar(select(TechnicianProfile).where(TechnicianProfile.slug == data.technician_id))
        if tech is None or tech.verification_status not in LISTED_STATUSES or tech.user.status != AccountStatus.ACTIVE:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Technician not found")
        ensure_bookable(tech.user)
        conv = db.scalar(
            select(Conversation).where(
                Conversation.customer_id == user.id, Conversation.technician_user_id == tech.user_id, Conversation.request_id.is_(None)
            )
        )
        if conv is None:
            conv = Conversation(customer_id=user.id, technician_user_id=tech.user_id)
            db.add(conv)
    else:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Provide a request or technician to message")
    db.commit()
    db.refresh(conv)
    return _conversation_summaries(db, [conv], user)[0]


@router.get("/conversations/{conversation_id}/messages", response_model=list[s.MessageOut])
def list_messages(request: Request, conversation_id: str, user: CurrentUser, db: DB, limit: int = Query(default=200, ge=1, le=500)):
    conv = _conversation_for(db, conversation_id, user)
    if support_viewer(request) is None:  # support looking at the chat must not mark it read
        unread = (Message.conversation_id == conv.id, Message.sender_id != user.id, Message.read_at.is_(None))
        # Open chats check every few seconds: only write when there is something new to mark read.
        if db.scalar(select(Message.id).where(*unread).limit(1)):
            db.execute(update(Message).where(*unread).values(read_at=utcnow()))
            db.commit()
    rows = db.scalars(select(Message).where(Message.conversation_id == conv.id).order_by(Message.created_at.desc()).limit(limit)).all()
    return [
        s.MessageOut(
            id=str(m.id),
            sender_id=str(m.sender_id),
            mine=m.sender_id == user.id,
            body=m.body,
            created_at=m.created_at,
            read_at=m.read_at,
            warning=warning_for(m.body) if m.sender_id != user.id else None,
        )
        for m in reversed(rows)
    ]


@router.post("/conversations/{conversation_id}/typing", response_model=s.Ok)
@limiter.limit("40/minute")
def typing(request: Request, conversation_id: str, user: VerifiedUser, db: DB):
    """The user is typing; the other person sees "typing…" for a few seconds."""
    conv = _conversation_for(db, conversation_id, user)
    if support_viewer(request) is None:
        presence.mark_typing(conv.id, user.id)
    return s.Ok(message="typing")


@router.get("/conversations/{conversation_id}/presence", response_model=s.PresenceOut)
def conversation_presence(conversation_id: str, user: CurrentUser, db: DB):
    conv = _conversation_for(db, conversation_id, user)
    return s.PresenceOut(other_typing=presence.others_typing(conv.id, user.id))


@router.post("/conversations/{conversation_id}/messages", response_model=s.MessageOut, status_code=status.HTTP_201_CREATED)
@limiter.limit("60/minute")
def send_message(request: Request, conversation_id: str, data: s.MessageCreateIn, user: VerifiedUser, db: DB):
    conv = _conversation_for(db, conversation_id, user)
    body = data.body.strip()
    if not body:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Message cannot be empty")
    msg = Message(conversation_id=conv.id, sender_id=user.id, body=body)
    db.add(msg)
    presence.stop_typing(conv.id, user.id)
    conv.last_message_at = utcnow()
    recipient = conv.technician_user_id if user.id == conv.customer_id else conv.customer_id
    # Collapse chat notifications: only notify if the recipient has no unread message notification
    # from this conversation (the link names the conversation, so two senders never merge).
    dashboard = "/technician/dashboard" if recipient == conv.technician_user_id else "/customer/dashboard"
    link = f"{dashboard}?section=messages&conversation={conv.id}"
    existing = db.scalar(
        select(Notification.id).where(
            Notification.user_id == recipient,
            Notification.kind == NotificationKind.MESSAGE,
            Notification.read_at.is_(None),
            Notification.link == link,
        )
    )
    if existing is None:
        # In-app only: chat is never emailed (emails are reserved for urgent items).
        notify(db, recipient, NotificationKind.MESSAGE, f"New message from {user.first_name}", f"“{body[:140]}”", link)
    db.commit()
    db.refresh(msg)
    return s.MessageOut(id=str(msg.id), sender_id=str(user.id), mine=True, body=msg.body, created_at=msg.created_at)


# ----------------------------------------------------------------- notifications


@router.get("/notifications", response_model=list[s.NotificationOut])
def list_notifications(user: CurrentUser, db: DB, limit: int = Query(default=30, ge=1, le=100)):
    rows = db.scalars(
        select(Notification).where(Notification.user_id == user.id).order_by(Notification.created_at.desc()).limit(limit)
    ).all()
    return [
        s.NotificationOut(
            id=str(n.id), kind=n.kind, title=n.title, detail=n.detail, link=n.link, unread=n.read_at is None, created_at=n.created_at
        )
        for n in rows
    ]


@router.post("/notifications/read-all", response_model=s.Ok)
def read_all_notifications(user: CurrentUser, db: DB):
    db.execute(update(Notification).where(Notification.user_id == user.id, Notification.read_at.is_(None)).values(read_at=utcnow()))
    db.commit()
    return s.Ok(message="All notifications marked as read")


@router.post("/notifications/{notification_id}/read", response_model=s.Ok)
def read_notification(notification_id: str, user: CurrentUser, db: DB):
    n = db.get(Notification, parse_uuid(notification_id, "Notification"))
    if n is None or n.user_id != user.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Notification not found")
    n.read_at = n.read_at or utcnow()
    db.commit()
    return s.Ok(message="Notification marked as read")


# ------------------------------------------------------------- saved technicians


def _tech_by_slug(db: DB, slug: str) -> TechnicianProfile:
    tech = db.scalar(select(TechnicianProfile).where(TechnicianProfile.slug == slug))
    if tech is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Technician not found")
    return tech


@router.get("/saved-technicians", response_model=list[s.TechnicianCardOut])
def list_saved(user: CustomerUser, db: DB):
    rows = (
        db.scalars(
            select(TechnicianProfile)
            .join(SavedTechnician, SavedTechnician.technician_id == TechnicianProfile.id)
            .where(SavedTechnician.customer_id == user.id, TechnicianProfile.verification_status.in_(LISTED_STATUSES))
            .order_by(SavedTechnician.created_at.desc())
            .options(selectinload(TechnicianProfile.services))
        )
        .unique()
        .all()
    )
    return [technician_card(t) for t in rows]


@router.put("/saved-technicians/{slug}", response_model=s.Ok)
def save_technician(slug: str, user: CustomerUser, db: DB):
    tech = _tech_by_slug(db, slug)
    exists = db.scalar(select(SavedTechnician.id).where(SavedTechnician.customer_id == user.id, SavedTechnician.technician_id == tech.id))
    if not exists:
        db.add(SavedTechnician(customer_id=user.id, technician_id=tech.id))
        db.commit()
    return s.Ok(message="Saved")


@router.delete("/saved-technicians/{slug}", response_model=s.Ok)
def unsave_technician(slug: str, user: CustomerUser, db: DB):
    tech = _tech_by_slug(db, slug)
    row = db.scalar(select(SavedTechnician).where(SavedTechnician.customer_id == user.id, SavedTechnician.technician_id == tech.id))
    if row:
        db.delete(row)
        db.commit()
    return s.Ok(message="Removed")


# ----------------------------------------------------------------------- reviews


@router.get("/reviews/mine", response_model=list[s.ReviewOut])
def my_reviews(user: CurrentUser, db: DB):
    stmt = select(Review).order_by(Review.created_at.desc())
    if user.role == UserRole.CUSTOMER:
        stmt = stmt.where(Review.customer_id == user.id)
    elif user.role == UserRole.TECHNICIAN:
        stmt = stmt.join(TechnicianProfile, TechnicianProfile.id == Review.technician_id).where(
            TechnicianProfile.user_id == user.id, Review.status != ReviewStatus.HIDDEN, Review.held.is_(False)
        )
    else:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Use the moderation queue")
    return [review_out(r) for r in db.scalars(stmt).unique().all()]


def _own_received_review(db: DB, review_id: str, user: User) -> Review:
    review = db.get(Review, parse_uuid(review_id, "Review"))
    if review is None or review.technician.user_id != user.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Review not found")
    return review


@router.post("/reviews/{review_id}/reply", response_model=s.ReviewOut)
def reply_to_review(review_id: str, data: s.ReplyIn, user: CurrentUser, db: DB):
    review = _own_received_review(db, review_id, user)
    review.reply = data.reply.strip()
    review.replied_at = utcnow()
    notify(db, review.customer_id, NotificationKind.REVIEW, f"{user.name} replied to your review", review.reply[:200])
    db.commit()
    db.refresh(review)
    return review_out(review)


MAX_REVIEW_PHOTOS = 3
REVIEW_PHOTO_DAYS = 30


@router.post("/reviews/{review_id}/photos", response_model=s.ReviewOut, status_code=status.HTTP_201_CREATED)
@limiter.limit("20/hour")
def add_review_photo(request: Request, review_id: str, data: s.PhotoIn, user: CurrentUser, db: DB):
    """The reviewer adds a photo of the repaired device to their review (up to three)."""
    review = db.get(Review, parse_uuid(review_id, "Review"))
    if review is None or review.customer_id != user.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Review not found")
    if aware(review.created_at) < utcnow() - timedelta(days=REVIEW_PHOTO_DAYS):
        raise HTTPException(status.HTTP_409_CONFLICT, f"Photos can be added within {REVIEW_PHOTO_DAYS} days of the review")
    photos = list(review.photos or [])
    if len(photos) >= MAX_REVIEW_PHOTOS:
        raise HTTPException(status.HTTP_409_CONFLICT, f"A review can have up to {MAX_REVIEW_PHOTOS} photos")
    photo = parse_photo(data.image)
    try:
        url = store_review_photo(str(review.id), f"{len(photos) + 1}-{int(utcnow().timestamp())}", photo)
    except MediaUploadError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "We couldn't save the photo right now. Try again shortly.") from exc
    review.photos = [*photos, url]
    db.commit()
    db.refresh(review)
    return review_out(review)


@router.delete("/reviews/{review_id}/photos/{index}", response_model=s.ReviewOut)
def delete_review_photo(review_id: str, index: int, user: CurrentUser, db: DB):
    review = db.get(Review, parse_uuid(review_id, "Review"))
    if review is None or (review.customer_id != user.id and user.role != UserRole.ADMIN):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Review not found")
    photos = list(review.photos or [])
    if not 0 <= index < len(photos):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Photo not found")
    review.photos = photos[:index] + photos[index + 1 :]
    db.commit()
    db.refresh(review)
    return review_out(review)


@router.post("/reviews/{review_id}/flag", response_model=s.Ok)
@limiter.limit("20/hour")
def flag_review(request: Request, review_id: str, data: s.FlagIn, user: VerifiedUser, db: DB):
    """Anyone signed in can report a review. It stays public until an administrator decides."""
    review = db.get(Review, parse_uuid(review_id, "Review"))
    if review is None or review.held or review.status == ReviewStatus.HIDDEN:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Review not found")
    if review.customer_id == user.id:
        raise HTTPException(status.HTTP_409_CONFLICT, "This is your own review. You can change it instead.")
    if review.status == ReviewStatus.VISIBLE:
        review.status = ReviewStatus.FLAGGED
        review.flag_reason = data.reason
        log_activity(db, "review.flagged", "Review flagged", f"{user.name} flagged a review: {data.reason}", ActivityTone.RED, user.id)
        notify_admins(
            db,
            NotificationKind.SYSTEM,
            "Flagged review",
            f"Review on {review.technician.user.name}: {data.reason}",
            "/admin/dashboard?section=moderation",
        )
        db.commit()
    return s.Ok(message="Review sent to moderation")


@router.post("/reports", response_model=s.Ok, status_code=status.HTTP_201_CREATED)
@limiter.limit("10/hour")
def create_report(request: Request, data: s.ReportIn, user: VerifiedUser, db: DB):
    request_id = None
    if data.request_id:
        request_id = load_request(db, data.request_id, user).id
    db.add(Report(reporter_id=user.id, target=data.target, reason=data.reason, details=data.details, request_id=request_id))
    log_activity(db, "report.created", "Report submitted", f"{user.name} reported {data.target}: {data.reason}", ActivityTone.RED, user.id)
    notify_admins(db, NotificationKind.SYSTEM, "New report", f"{user.name}: {data.reason}", "/admin/dashboard?section=moderation")
    db.commit()
    return s.Ok(message="Thanks — our trust & safety team will review this report.")
