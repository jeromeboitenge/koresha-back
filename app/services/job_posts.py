"""Posted problems: which technicians can take them, who is told, and when they end."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.enums import AccountStatus, NotificationKind, ServiceMode, VerificationStatus
from app.models import JobPost, TechnicianProfile, User
from app.services.core import notify
from app.services.geo import distance_km
from app.services.ranking import DEFAULT_MEAN, rank_of, recommended_score
from app.services.samples import bookable

OPEN, FILLED, CANCELLED, EXPIRED = "open", "filled", "cancelled", "expired"
PENDING, CHOSEN, CLOSED = "pending", "chosen", "closed"
MAX_OFFERS = 10
MAX_TOLD = 25  # technicians notified about one post
REACH_KM = 40  # when a technician hasn't said how far they travel, or for bringing a device to a workshop


def distance_to(tech: TechnicianProfile, post: JobPost) -> float | None:
    if not tech.has_location or post.latitude is None or post.longitude is None:
        return None
    return round(distance_km(post.latitude, post.longitude, tech.latitude, tech.longitude), 1)


def can_offer(tech: TechnicianProfile) -> bool:
    """Only technicians Koresha checked may answer posts."""
    return tech.verification_status == VerificationStatus.VERIFIED and tech.user.status == AccountStatus.ACTIVE and bookable(tech.user)


def fits(tech: TechnicianProfile, post: JobPost) -> bool:
    """The technician repairs this kind of device, in the way the customer wants, close enough to them."""
    if post.category_slug not in (tech.category_slugs or []) or post.service_mode.value not in (tech.service_modes or []):
        return False
    if tech.user_id == post.customer_id:
        return False
    distance = distance_to(tech, post)
    if distance is None:
        return True  # without both positions we can't rule anyone out
    limit = REACH_KM if post.service_mode == ServiceMode.IN_SHOP else (tech.service_radius_km or REACH_KM)
    return distance <= limit


def tell_technicians(db: Session, post: JobPost) -> int:
    """Notify the closest, best matching technicians (no commit). Returns how many."""
    techs = db.scalars(
        select(TechnicianProfile)
        .join(User, User.id == TechnicianProfile.user_id)
        .where(TechnicianProfile.verification_status == VerificationStatus.VERIFIED, User.status == AccountStatus.ACTIVE)
    ).unique()
    matching = [t for t in techs if can_offer(t) and fits(t, post)]

    def order(t: TechnicianProfile) -> tuple[bool, float]:
        distance = distance_to(t, post)
        # Known distances first; a well-rated technician is worth a few more kilometres.
        return distance is None, (distance or 0) - 3 * recommended_score(rank_of(t), DEFAULT_MEAN)

    matching.sort(key=order)
    for tech in matching[:MAX_TOLD]:
        distance = distance_to(tech, post)
        notify(
            db,
            tech.user_id,
            NotificationKind.REQUEST,
            f"New job near you: {post.device}" if distance is not None else f"New job: {post.device}",
            f"{post.area}{f' · {distance:g} km' if distance is not None else ''}. {post.issue[:160]}",
            "/technician/dashboard?section=find",
        )
    return len(matching[:MAX_TOLD])


def close_offers(post: JobPost) -> None:
    for offer in post.offers:
        if offer.status == PENDING:
            offer.status = CLOSED


def expire_posts(db: Session, now: datetime) -> int:
    """End the posts whose time is up. Commits. Returns how many."""
    ended = 0
    for post in db.scalars(
        select(JobPost).where(JobPost.status == OPEN, JobPost.expires_at <= now).with_for_update(of=JobPost, skip_locked=True)
    ).unique():
        ended += 1
        post.status = EXPIRED
        waiting = sum(o.status == PENDING for o in post.offers)
        close_offers(post)
        notify(
            db,
            post.customer_id,
            NotificationKind.REQUEST,
            f"{post.code} has ended",
            (
                f"You didn't choose one of the {waiting} offers for your {post.device}. "
                if waiting
                else f"No offer came for your {post.device}. "
            )
            + "You can post it again or contact a technician directly.",
            "/customer/dashboard?section=posts",
        )
    db.commit()
    return ended
