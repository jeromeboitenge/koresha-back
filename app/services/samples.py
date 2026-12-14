"""Sample technicians: example profiles that show visitors what Koresha looks like before real
technicians have joined.

They are honest about what they are. Every sample uses an @demo.koresha address, so they are
easy to remove (admin dashboard → Demo data, or `python -m app.cleanup_demo`). Where samples are
not "live" (production, unless ALLOW_DEMO_LOGINS is on), the website labels them "Sample profile",
nobody can book or message them, search engines don't index them, they are listed after real
technicians, and they are left out of the platform numbers. They have no phone, no map pin, no
verified badge, no completed jobs and no reviews, and nobody knows their passwords.
"""

import json
import re
import secrets
from pathlib import Path

from fastapi import HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.enums import UserRole, VerificationStatus
from app.core.security import hash_password, utcnow
from app.models import ServiceCategory, TechnicianProfile, TechnicianService, User
from app.services.accounts import DEFAULT_PREFERENCES, split_name, unique_technician_slug
from app.services.currency import usd_text_to_rwf, usd_to_rwf
from app.services.email import UNDELIVERABLE_DOMAINS

SAMPLE_DOMAIN = UNDELIVERABLE_DOMAINS[0]  # "demo.koresha", the same domain as app.seed
_DATA_FILE = Path(__file__).resolve().parent.parent / "seed_data" / "marketplace.json"
# The fixtures were written with US cities.
_RWANDA_CITIES = {
    "Austin, TX": "Gasabo, Kigali",
    "Seattle, WA": "Musanze",
    "Chicago, IL": "Kicukiro, Kigali",
    "Atlanta, GA": "Huye",
    "Denver, CO": "Rubavu",
    "Phoenix, AZ": "Rwamagana",
}


def is_sample(user: User) -> bool:
    return user.email.lower().endswith(f"@{SAMPLE_DOMAIN}")


def sample_email_clause():
    """SQL condition: the user is a sample/demo account."""
    return func.lower(User.email).like(f"%@{SAMPLE_DOMAIN}")


def samples_are_live() -> bool:
    """Development and demo deployments treat demo accounts like real ones (to try every flow)."""
    settings = get_settings()
    return not settings.is_production or settings.allow_demo_logins


def bookable(user: User) -> bool:
    return samples_are_live() or not is_sample(user)


def ensure_bookable(user: User) -> None:
    if not bookable(user):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "This is a sample profile that shows how Koresha works, so it can't be booked or messaged. Please choose another technician.",
        )


def sample_technician_count(db: Session) -> int:
    return (
        db.scalar(
            select(func.count())
            .select_from(TechnicianProfile)
            .join(User, User.id == TechnicianProfile.user_id)
            .where(sample_email_clause())
        )
        or 0
    )


def _price_cents(label: str) -> tuple[int, str | None]:
    """'$45' → (6,300,000, None); '$120+' → (..., '+'). Fixture prices are US dollars."""
    match = re.search(r"[\d,.]+", label)
    dollars = float(match.group().replace(",", "")) if match else 0.0
    return usd_to_rwf(dollars) * 100, "+" if label.strip().endswith("+") else None


def _ensure_categories(db: Session, data: dict) -> None:
    """A fresh database may have no repair categories yet; samples need them to be listed."""
    if db.scalar(select(ServiceCategory.id).limit(1)):
        return
    for order, c in enumerate(data["SERVICE_CATEGORIES"]):
        db.add(
            ServiceCategory(
                slug=c["id"],
                name=c["name"],
                short_name=c["shortName"],
                description=c["description"],
                starting_price_cents=usd_to_rwf(c["startingPrice"]) * 100,
                turnaround=c["turnaround"],
                common_fixes=c["commonFixes"],
                repairs=[{**r, "price": usd_text_to_rwf(r["price"])} for r in c["repairs"]],
                popular_devices=c["popularDevices"],
                sort_order=order,
            )
        )
    db.flush()


def add_sample_technicians(db: Session) -> int:
    """Create the sample technicians, unless they already exist. Returns how many were added.

    Only creates rows; never changes existing data, so it is safe on a live database.
    """
    if sample_technician_count(db):
        return 0
    data = json.loads(_DATA_FILE.read_text(encoding="utf-8"))
    _ensure_categories(db, data)
    known_categories = set(db.scalars(select(ServiceCategory.slug)))
    now = utcnow()
    added = 0
    for t in data["TECHNICIANS"]:
        email = f"{t['id'].replace('-', '.')}@{SAMPLE_DOMAIN}"
        if db.scalar(select(User.id).where(func.lower(User.email) == email)):
            continue
        first, last = split_name(t["name"])
        user = User(
            email=email,
            password_hash=hash_password(secrets.token_urlsafe(32)),  # nobody can sign in
            first_name=first,
            last_name=last,
            role=UserRole.TECHNICIAN,
            city=_RWANDA_CITIES.get(t["location"], t["location"]),
            avatar_url=t["avatar"],
            email_verified_at=now,
            preferences=dict(DEFAULT_PREFERENCES),
        )
        db.add(user)
        db.flush()
        categories = [c for c in t["categories"] if c in known_categories] or sorted(known_categories)[:1]
        profile = TechnicianProfile(
            user_id=user.id,
            slug=unique_technician_slug(db, t["id"]),  # e.g. "marcus-vance", or "marcus-vance-2" if taken
            title=t["title"],
            specialization=t["specialization"],
            bio=t["bio"],
            years_experience=t["experienceYears"],
            category_slugs=categories,
            skills=t["skills"],
            languages=t["languages"],
            certifications=t["certifications"],
            service_modes=t["serviceModes"],
            response_time=t["responseTime"],
            warranty_days=t["warrantyDays"],
            available_today=t["availableToday"],
            next_available=t["nextAvailable"],
            completed_jobs=0,
            # Listed in the marketplace, but the website never shows samples as verified.
            verification_status=VerificationStatus.VERIFIED,
            verified_at=now,
            verification_submitted_at=now,
            verification_checks=[],
        )
        db.add(profile)
        db.flush()
        for order, svc in enumerate(t["services"]):
            amount, note = _price_cents(svc["price"])
            db.add(
                TechnicianService(
                    technician_id=profile.id,
                    name=svc["name"],
                    price_cents=amount,
                    price_note=note,
                    duration=svc["duration"],
                    category_slug=categories[0],
                    sort_order=order,
                )
            )
        added += 1
    db.flush()
    return added
