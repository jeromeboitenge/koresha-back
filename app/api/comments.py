"""What people say on a technician's public profile: every review, and comments.

Reviews carry the stars and need a finished repair. Comments need only a signed-in customer, so they
never change the rating, and each shows whether its author really had a repair done by the technician.
Reading both needs no account.
"""

from datetime import timedelta
from typing import Literal

from fastapi import APIRouter, HTTPException, Query, Request, status
from sqlalchemy import func, select

from app import schemas as s
from app.api.public import listed_technician
from app.core.deps import DB, CurrentUser, VerifiedCustomer, VerifiedUser, parse_uuid
from app.core.enums import ActivityTone, NotificationKind, RequestStatus, ReviewStatus, UserRole
from app.core.ratelimit import limiter
from app.core.security import aware, utcnow
from app.models import RepairRequest, Review, TechnicianComment, TechnicianProfile, User
from app.services.comment_checks import reason_to_hold
from app.services.core import log_activity, notify, notify_admins, recalculate_rating, review_out
from app.services.samples import ensure_bookable

router = APIRouter(tags=["comments"])

MODERATION = "/admin/dashboard?section=moderation"
COMMENTS_A_DAY = 5  # by one person on one technician
REVIEW_EDIT_DAYS = 30


def _public(model):
    return (model.status != ReviewStatus.HIDDEN) & model.held.is_(False)


# ----------------------------------------------------------------------- reviews


@router.get("/technicians/{slug}/reviews", response_model=s.Page[s.ReviewOut])
def technician_reviews(
    slug: str,
    db: DB,
    rating: int | None = Query(default=None, ge=1, le=5),
    with_photos: bool = Query(default=False, alias="withPhotos"),
    sort: Literal["newest", "highest", "lowest"] = "newest",
    limit: int = Query(default=10, ge=1, le=50),
    offset: int = Query(default=0, ge=0),
):
    tech = listed_technician(db, slug)
    where = [Review.technician_id == tech.id, _public(Review)]
    if rating:
        where.append(Review.rating == rating)
    if with_photos:
        where.append(func.json_array_length(Review.photos) > 0)
    order = {"highest": [Review.rating.desc()], "lowest": [Review.rating.asc()]}.get(sort, [])
    total = db.scalar(select(func.count(Review.id)).where(*where)) or 0
    rows = db.scalars(select(Review).where(*where).order_by(*order, Review.created_at.desc(), Review.id).limit(limit).offset(offset))
    return s.Page(items=[review_out(r) for r in rows.unique()], total=total, limit=limit, offset=offset)


@router.patch("/reviews/{review_id}", response_model=s.ReviewOut)
def edit_review(review_id: str, data: s.ReviewCreateIn, user: VerifiedCustomer, db: DB):
    """The customer corrects their own review, e.g. after the technician put a problem right."""
    review = db.get(Review, parse_uuid(review_id, "Review"))
    if review is None or review.customer_id != user.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Review not found")
    if review.status != ReviewStatus.VISIBLE:
        raise HTTPException(status.HTTP_409_CONFLICT, "Koresha is checking or has hidden this review, so it can't be changed")
    if aware(review.created_at) < utcnow() - timedelta(days=REVIEW_EDIT_DAYS):
        raise HTTPException(status.HTTP_409_CONFLICT, f"A review can be changed within {REVIEW_EDIT_DAYS} days")
    before = review.rating
    review.rating, review.comment, review.edited_at = data.rating, data.comment, utcnow()
    db.flush()
    recalculate_rating(db, review.technician)
    if before != data.rating:  # kept so support can see pressure to change a bad rating
        detail = f"{user.name} changed a review of {review.technician.user.name} from {before} to {data.rating} stars."
        log_activity(db, "review.edited", "Review changed", detail, ActivityTone.BRAND, user.id)
    notify(
        db,
        review.technician.user_id,
        NotificationKind.REVIEW,
        f"{user.name} changed their review",
        f"It is now {data.rating} star{'s' if data.rating > 1 else ''}.",
        "/technician/dashboard?section=reviews",
    )
    db.commit()
    db.refresh(review)
    return review_out(review)


# ---------------------------------------------------------------------- comments


def _comments_out(db: DB, comments: list[TechnicianComment]) -> list[s.CommentOut]:
    """One query tells which authors had a repair completed by the technician they comment on."""
    pairs = set()
    if comments:
        pairs = {
            (customer, technician)
            for customer, technician in db.execute(
                select(RepairRequest.customer_id, RepairRequest.technician_id)
                .where(
                    RepairRequest.status == RequestStatus.COMPLETED,
                    RepairRequest.customer_id.in_({c.author_id for c in comments}),
                    RepairRequest.technician_id.in_({c.technician_id for c in comments}),
                )
                .distinct()
            )
        }
    return [
        s.CommentOut(
            id=str(c.id),
            author=c.author.name,
            author_initials=c.author.initials,
            repaired=(c.author_id, c.technician_id) in pairs,
            body=c.body,
            reply=c.reply,
            created_at=c.created_at,
            technician_id=c.technician.slug,
            technician_name=c.technician.user.name,
            status=c.status,
            held=c.held,
        )
        for c in comments
    ]


@router.get("/technicians/{slug}/comments", response_model=s.Page[s.CommentOut])
def technician_comments(slug: str, db: DB, limit: int = Query(default=10, ge=1, le=50), offset: int = Query(default=0, ge=0)):
    tech = listed_technician(db, slug)
    where = [TechnicianComment.technician_id == tech.id, _public(TechnicianComment)]
    total = db.scalar(select(func.count(TechnicianComment.id)).where(*where)) or 0
    newest = select(TechnicianComment).where(*where).order_by(TechnicianComment.created_at.desc(), TechnicianComment.id)
    rows = list(db.scalars(newest.limit(limit).offset(offset)).unique())
    return s.Page(items=_comments_out(db, rows), total=total, limit=limit, offset=offset)


@router.post("/technicians/{slug}/comments", response_model=s.CommentOut, status_code=status.HTTP_201_CREATED)
@limiter.limit("10/hour")
def add_comment(request: Request, slug: str, data: s.CommentIn, user: VerifiedCustomer, db: DB):
    tech = listed_technician(db, slug)
    ensure_bookable(tech.user)
    recent = db.scalars(
        select(TechnicianComment.body).where(
            TechnicianComment.author_id == user.id,
            TechnicianComment.technician_id == tech.id,
            TechnicianComment.created_at >= utcnow() - timedelta(days=1),
        )
    ).all()
    if data.body in recent:
        raise HTTPException(status.HTTP_409_CONFLICT, "You already posted this comment")
    if len(recent) >= COMMENTS_A_DAY:
        raise HTTPException(status.HTTP_409_CONFLICT, "You have commented on this technician several times today. Try again tomorrow.")
    comment = TechnicianComment(technician_id=tech.id, author_id=user.id, body=data.body)
    if reason := reason_to_hold(data.body, user, tech.user):
        comment.held, comment.status, comment.flag_reason = True, ReviewStatus.FLAGGED, reason
        notify_admins(db, NotificationKind.REVIEW, "A comment needs checking", f"{user.name} about {tech.user.name}. {reason}.", MODERATION)
    else:
        link = "/technician/dashboard?section=reviews"
        notify(db, tech.user_id, NotificationKind.REVIEW, f"{user.name} commented on your profile", data.body[:200], link)
    db.add(comment)
    db.commit()
    db.refresh(comment)
    return _comments_out(db, [comment])[0]


@router.get("/comments/mine", response_model=list[s.CommentOut])
def my_comments(user: CurrentUser, db: DB):
    """A customer's own comments (also those being checked); for a technician, the ones on their profile."""
    stmt = select(TechnicianComment).order_by(TechnicianComment.created_at.desc()).limit(200)
    if user.role == UserRole.TECHNICIAN:
        profile = select(TechnicianProfile.id).where(TechnicianProfile.user_id == user.id)
        stmt = stmt.where(TechnicianComment.technician_id.in_(profile), _public(TechnicianComment))
    else:
        stmt = stmt.where(TechnicianComment.author_id == user.id)
    return _comments_out(db, list(db.scalars(stmt).unique()))


def _comment(db: DB, comment_id: str, user: User) -> TechnicianComment:
    comment = db.get(TechnicianComment, parse_uuid(comment_id, "Comment"))
    public = comment is not None and comment.status != ReviewStatus.HIDDEN and not comment.held
    if comment is None or not (public or comment.author_id == user.id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Comment not found")
    return comment


@router.delete("/comments/{comment_id}", response_model=s.Ok)
def delete_comment(comment_id: str, user: CurrentUser, db: DB):
    comment = _comment(db, comment_id, user)
    if comment.author_id != user.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Comment not found")
    db.delete(comment)
    db.commit()
    return s.Ok(message="Comment deleted")


@router.post("/comments/{comment_id}/reply", response_model=s.CommentOut)
def reply_to_comment(comment_id: str, data: s.ReplyIn, user: CurrentUser, db: DB):
    comment = _comment(db, comment_id, user)
    if comment.technician.user_id != user.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Comment not found")
    comment.reply, comment.replied_at = data.reply.strip(), utcnow()
    link = f"/technicians/{comment.technician.slug}#comments"
    notify(db, comment.author_id, NotificationKind.REVIEW, f"{user.name} replied to your comment", comment.reply[:200], link)
    db.commit()
    db.refresh(comment)
    return _comments_out(db, [comment])[0]


@router.post("/comments/{comment_id}/flag", response_model=s.Ok)
@limiter.limit("20/hour")
def flag_comment(request: Request, comment_id: str, data: s.FlagIn, user: VerifiedUser, db: DB):
    """Anyone signed in can report a comment. It stays public until an administrator decides."""
    comment = _comment(db, comment_id, user)
    if comment.author_id == user.id:
        raise HTTPException(status.HTTP_409_CONFLICT, "This is your own comment. You can delete it instead.")
    if comment.status == ReviewStatus.VISIBLE:
        comment.status, comment.flag_reason = ReviewStatus.FLAGGED, data.reason
        about = comment.technician.user.name
        log_activity(db, "comment.flagged", "Comment reported", f"{user.name} on {about}: {data.reason}", ActivityTone.RED, user.id)
        notify_admins(db, NotificationKind.SYSTEM, "Reported comment", f"Comment on {about}: {data.reason}", MODERATION)
        db.commit()
    return s.Ok(message="Thank you. Koresha will check this comment.")
