import math
from datetime import timedelta
from statistics import median
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy import func, select
from sqlalchemy.orm import selectinload

from app import schemas as s
from app.core.deps import DB
from app.core.enums import AccountStatus, RequestStatus, ServiceMode, VerificationStatus
from app.core.security import aware, utcnow
from app.models import RepairRequest, ServiceCategory, TechnicianProfile, User
from app.services.availability import availability
from app.services.core import category_out, technician_card, technician_detail
from app.services.geo import distance_km
from app.services.ranking import marketplace_mean, rank_of, recommended_score, trusted_rating
from app.services.samples import is_sample, sample_email_clause, samples_are_live

router = APIRouter(tags=["marketplace"])

LISTED_STATUSES = (VerificationStatus.VERIFIED, VerificationStatus.PENDING)
Sort = Literal["recommended", "rating", "reviews", "experience", "price-low", "nearest"]


def _cacheable(response: Response) -> None:
    """These pages are the same for every visitor: browsers and the hosting edge may keep them briefly."""
    response.headers["Cache-Control"] = "public, max-age=30, s-maxage=60, stale-while-revalidate=300"


PUBLIC_CACHE = [Depends(_cacheable)]


def _listed(*columns):
    """Technicians visible in the marketplace. Pending applicants are listed without the verified badge.
    Pass columns to read only those instead of whole profiles."""
    stmt = (
        select(*(columns or (TechnicianProfile,)))
        .join(User, User.id == TechnicianProfile.user_id)
        .where(
            User.status == AccountStatus.ACTIVE,
            User.email_verified_at.is_not(None),
            TechnicianProfile.verification_status.in_(LISTED_STATUSES),
            TechnicianProfile.services.any(),
        )
    )
    return stmt if columns else stmt.options(selectinload(TechnicianProfile.services))


def _counted(*columns):
    """Technicians behind the public numbers: sample profiles don't count on the live site."""
    stmt = _listed(*columns)
    return stmt if samples_are_live() else stmt.where(~sample_email_clause())


def _category_stats(db: DB) -> dict[str, tuple[int, float]]:
    stats: dict[str, list[float]] = {}
    for slugs, rating in db.execute(_counted(TechnicianProfile.category_slugs, TechnicianProfile.rating_average)):
        for slug in slugs or []:
            stats.setdefault(slug, []).append(float(rating or 0))
    return {k: (len(v), sum(v) / len(v) if v else 0.0) for k, v in stats.items()}


@router.get("/categories", response_model=list[s.CategoryOut], dependencies=PUBLIC_CACHE)
def list_categories(db: DB):
    stats = _category_stats(db)
    rows = db.scalars(select(ServiceCategory).where(ServiceCategory.is_active).order_by(ServiceCategory.sort_order)).all()
    return [category_out(c, *stats.get(c.slug, (0, 0.0))) for c in rows]


@router.get("/categories/{slug}", response_model=s.CategoryOut, dependencies=PUBLIC_CACHE)
def get_category(slug: str, db: DB):
    category = db.scalar(select(ServiceCategory).where(ServiceCategory.slug == slug, ServiceCategory.is_active))
    if category is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Category not found")
    return category_out(category, *_category_stats(db).get(slug, (0, 0.0)))


@router.get("/technicians", response_model=s.Page[s.TechnicianCardOut], dependencies=PUBLIC_CACHE)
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

    # Order first, then build full cards for the requested page only.
    ranks = [rank_of(t) for t in techs]
    mean = marketplace_mean(ranks)
    distances: dict[str, float] = {}
    if lat is not None and lng is not None:
        distances = {t.slug: round(distance_km(lat, lng, t.latitude, t.longitude), 1) for t in techs if t.has_location}
    rows = list(zip(techs, ranks, strict=True))
    if sort == "nearest":
        # Technicians who pinned their workshop come first, closest first; the rest keep their order.
        rows.sort(key=lambda row: distances.get(row[0].slug, math.inf))
    elif sort == "rating":
        # A trusted rating, so one 5-star review doesn't outrank dozens of good ones.
        rows.sort(key=lambda row: (trusted_rating(row[1].rating, row[1].review_count, mean), row[1].review_count), reverse=True)
    elif sort == "reviews":
        rows.sort(key=lambda row: row[1].review_count, reverse=True)
    elif sort == "experience":
        rows.sort(key=lambda row: row[0].years_experience, reverse=True)
    elif sort == "price-low":
        rows.sort(key=lambda row: min((item.price_cents for item in row[0].services), default=0))
    else:
        rows.sort(key=lambda row: recommended_score(row[1], mean), reverse=True)
    rows.sort(key=lambda row: is_sample(row[0].user))  # stable: real technicians first, each group in the chosen order
    page = [technician_card(t).model_copy(update={"distance_km": distances.get(t.slug)}) for t, _ in rows[offset : offset + limit]]
    return s.Page(items=page, total=len(rows), limit=limit, offset=offset)


def within_radius(tech: TechnicianProfile, lat: float, lng: float) -> bool:
    return distance_km(lat, lng, tech.latitude, tech.longitude) <= (tech.service_radius_km or 0)


@router.get("/technicians/{slug}", response_model=s.TechnicianDetailOut, dependencies=PUBLIC_CACHE)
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


@router.get("/stats", response_model=s.PlatformStatsOut, dependencies=PUBLIC_CACHE)
def platform_stats(db: DB):
    columns = (TechnicianProfile.completed_jobs, TechnicianProfile.review_count, TechnicianProfile.rating_average, User.city)
    verified = db.execute(_counted(*columns).where(TechnicianProfile.verification_status == VerificationStatus.VERIFIED)).all()
    completed = db.scalar(select(func.count(RepairRequest.id)).where(RepairRequest.status == RequestStatus.COMPLETED)) or 0
    lifetime_jobs = sum(t.completed_jobs for t in verified)
    reviews = sum(t.review_count for t in verified)
    avg = sum(float(t.rating_average) * t.review_count for t in verified) / reviews if reviews else 0
    cities = sorted({t.city for t in verified if t.city})
    return s.PlatformStatsOut(
        devices_repaired=max(lifetime_jobs, completed),
        average_rating=round(avg, 1),
        verified_technicians=len(verified),
        median_response=_median_response(db),
        locations=cities,
    )


def _median_response(db: DB) -> str:
    recent = utcnow() - timedelta(days=180)
    rows = db.execute(
        select(RepairRequest.created_at, RepairRequest.accepted_at).where(
            RepairRequest.accepted_at.is_not(None), RepairRequest.post_id.is_(None), RepairRequest.created_at >= recent
        )
    ).all()
    minutes = [(aware(acc) - aware(created)).total_seconds() / 60 for created, acc in rows]
    minutes = [m for m in minutes if m >= 0]
    if not minutes:
        return "—"
    value = median(minutes)
    return f"{round(value)} min" if value < 90 else f"{value / 60:.1f} hrs"
