from statistics import median
from typing import Literal

from fastapi import APIRouter, HTTPException, Query, status
from sqlalchemy import func, select
from sqlalchemy.orm import selectinload

from app import schemas as s
from app.core.deps import DB
from app.core.enums import AccountStatus, RequestStatus, ServiceMode, VerificationStatus
from app.core.security import aware
from app.models import RepairRequest, ServiceCategory, TechnicianProfile, User
from app.services.availability import availability
from app.services.core import category_out, technician_card, technician_detail
from app.services.geo import distance_km
from app.services.ranking import marketplace_mean, recommended_score, trusted_rating
from app.services.samples import sample_email_clause, samples_are_live

router = APIRouter(tags=["marketplace"])

LISTED_STATUSES = (VerificationStatus.VERIFIED, VerificationStatus.PENDING)
Sort = Literal["recommended", "rating", "reviews", "experience", "price-low", "nearest"]


def _listed():
    """Technicians visible in the marketplace. Pending applicants are listed without the verified badge."""
    return (
        select(TechnicianProfile)
        .join(User, User.id == TechnicianProfile.user_id)
        .where(
            User.status == AccountStatus.ACTIVE,
            User.email_verified_at.is_not(None),
            TechnicianProfile.verification_status.in_(LISTED_STATUSES),
            TechnicianProfile.services.any(),
        )
        .options(selectinload(TechnicianProfile.services))
    )


def _counted():
    """Technicians behind the public numbers: sample profiles don't count on the live site."""
    stmt = _listed()
    return stmt if samples_are_live() else stmt.where(~sample_email_clause())


def _category_stats(db: DB) -> dict[str, tuple[int, float]]:
    stats: dict[str, list[float]] = {}
    for tech in db.scalars(_counted()).all():
        for slug in tech.category_slugs or []:
            stats.setdefault(slug, []).append(float(tech.rating_average or 0))
    return {k: (len(v), sum(v) / len(v) if v else 0.0) for k, v in stats.items()}


@router.get("/categories", response_model=list[s.CategoryOut])
def list_categories(db: DB):
    stats = _category_stats(db)
    rows = db.scalars(select(ServiceCategory).where(ServiceCategory.is_active).order_by(ServiceCategory.sort_order)).all()
    return [category_out(c, *stats.get(c.slug, (0, 0.0))) for c in rows]


@router.get("/categories/{slug}", response_model=s.CategoryOut)
def get_category(slug: str, db: DB):
    category = db.scalar(select(ServiceCategory).where(ServiceCategory.slug == slug, ServiceCategory.is_active))
    if category is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Category not found")
    return category_out(category, *_category_stats(db).get(slug, (0, 0.0)))


@router.get("/technicians", response_model=s.Page[s.TechnicianCardOut])
def list_technicians(
    db: DB,
    q: str | None = Query(default=None, max_length=120),
    location: str | None = Query(default=None, max_length=120),
    category: str | None = Query(default=None, max_length=100),
    min_rating: float = Query(default=0, alias="minRating", ge=0, le=5),
    verified_only: bool = Query(default=False, alias="verifiedOnly"),
    available_today: bool = Query(default=False, alias="availableToday"),
    mode: ServiceMode | None = Query(default=None, description="Only technicians offering this service mode"),
    sort: Sort = "recommended",
    limit: int = Query(default=24, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    lat: float | None = Query(default=None, ge=-90, le=90, description="Visitor latitude, for distances"),
    lng: float | None = Query(default=None, ge=-180, le=180, description="Visitor longitude, for distances"),
):
    stmt = _listed()
    if min_rating > 0:
        stmt = stmt.where(TechnicianProfile.rating_average >= min_rating)
    if verified_only:
        stmt = stmt.where(TechnicianProfile.verification_status == VerificationStatus.VERIFIED, ~sample_email_clause())
    if available_today:
        stmt = stmt.where(TechnicianProfile.available_today.is_(True))
    if location and location.strip().lower() not in ("", "all locations"):
        stmt = stmt.where(func.lower(User.city).contains(location.strip().lower()))
    techs = list(db.scalars(stmt).unique().all())

    # JSON-array filters and free-text search run in Python so they behave identically on
    # PostgreSQL and SQLite; the marketplace is small enough that this stays cheap.
    if category and category != "all":
        techs = [t for t in techs if category in (t.category_slugs or [])]
    if mode is not None:
        techs = [t for t in techs if mode.value in (t.service_modes or [])]
        if mode != ServiceMode.IN_SHOP and lat is not None and lng is not None:
            # Home visits and pickups: drop technicians whose stated travel area doesn't reach the visitor.
            techs = [t for t in techs if not (t.has_location and t.service_radius_km) or within_radius(t, lat, lng)]
    if q and q.strip():
        needle = q.strip().lower()

        def haystack(t: TechnicianProfile) -> str:
            parts = [t.user.name, t.title, t.specialization, t.user.city or "", *t.skills, *(x.name for x in t.services)]
            return " ".join(parts).lower()

        techs = [t for t in techs if needle in haystack(t)]

    cards = [technician_card(t) for t in techs]
    if lat is not None and lng is not None:
        by_id = {t.slug: t for t in techs}
        cards = [
            c.model_copy(update={"distance_km": round(distance_km(lat, lng, t.latitude, t.longitude), 1)})
            if (t := by_id[c.id]).has_location
            else c
            for c in cards
        ]
    if sort == "nearest":
        # Technicians who pinned their workshop come first, closest first; the rest keep their order.
        cards.sort(key=lambda c: (c.distance_km is None, c.distance_km or 0))
    elif sort == "rating":
        # A trusted rating, so one 5-star review doesn't outrank dozens of good ones.
        mean = marketplace_mean(cards)
        cards.sort(key=lambda c: (trusted_rating(c.rating, c.review_count, mean), c.review_count), reverse=True)
    elif sort == "reviews":
        cards.sort(key=lambda c: c.review_count, reverse=True)
    elif sort == "experience":
        cards.sort(key=lambda c: c.experience_years, reverse=True)
    elif sort == "price-low":
        cards.sort(key=lambda c: c.starting_price)
    else:
        mean = marketplace_mean(cards)
        cards.sort(key=lambda c: recommended_score(c, mean), reverse=True)
    cards.sort(key=lambda c: c.sample)  # stable: real technicians first, each group in the chosen order
    return s.Page(items=cards[offset : offset + limit], total=len(cards), limit=limit, offset=offset)


def within_radius(tech: TechnicianProfile, lat: float, lng: float) -> bool:
    return distance_km(lat, lng, tech.latitude, tech.longitude) <= (tech.service_radius_km or 0)


@router.get("/technicians/{slug}", response_model=s.TechnicianDetailOut)
def get_technician(slug: str, db: DB):
    tech = db.scalar(_listed().where(TechnicianProfile.slug == slug))
    if tech is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Technician not found")
    return technician_detail(db, tech)


@router.get("/technicians/{slug}/availability", response_model=list[s.AvailabilityDayOut])
def technician_availability(slug: str, db: DB, days: int = Query(default=7, ge=1, le=14)):
    """Bookable hourly slots for the next days, in Rwanda time. Taken and past slots are marked unavailable."""
    tech = db.scalar(_listed().where(TechnicianProfile.slug == slug))
    if tech is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Technician not found")
    return availability(db, tech, days)


@router.get("/stats", response_model=s.PlatformStatsOut)
def platform_stats(db: DB):
    verified = db.scalars(_counted().where(TechnicianProfile.verification_status == VerificationStatus.VERIFIED)).all()
    completed = db.scalar(select(func.count(RepairRequest.id)).where(RepairRequest.status == RequestStatus.COMPLETED)) or 0
    lifetime_jobs = sum(t.completed_jobs for t in verified)
    reviews = sum(t.review_count for t in verified)
    avg = sum(float(t.rating_average) * t.review_count for t in verified) / reviews if reviews else 0
    cities = sorted({t.user.city for t in verified if t.user.city})
    return s.PlatformStatsOut(
        devices_repaired=max(lifetime_jobs, completed),
        average_rating=round(avg, 1),
        verified_technicians=len(verified),
        median_response=_median_response(db),
        locations=cities,
    )


def _median_response(db: DB) -> str:
    rows = db.execute(select(RepairRequest.created_at, RepairRequest.accepted_at).where(RepairRequest.accepted_at.is_not(None))).all()
    minutes = [(aware(acc) - aware(created)).total_seconds() / 60 for created, acc in rows]
    minutes = [m for m in minutes if m >= 0]
    if not minutes:
        return "—"
    value = median(minutes)
    return f"{round(value)} min" if value < 90 else f"{value / 60:.1f} hrs"
