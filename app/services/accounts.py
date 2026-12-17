"""Creating accounts: shared by self sign-up and administrators adding people."""

import re
import secrets

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.enums import VerificationStatus
from app.core.security import utcnow
from app.models import ServiceCategory, TechnicianProfile, User

# Device label of a support-view session, so the person sees it in their list of signed-in devices.
SUPPORT_VIEW_AGENT = "Koresha support (read-only)"
DEFAULT_PREFERENCES = {"requestUpdates": True, "messages": True, "reminders": True, "sms": True, "marketing": False}
# No look-alike characters (0/o, 1/l/i), so a password read out over the phone is typed right.
_PASSWORD_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"


def split_name(full_name: str) -> tuple[str, str]:
    first, _, last = full_name.strip().partition(" ")
    return first.strip(), last.strip()


def temporary_password() -> str:
    """A random password to hand to someone once, e.g. "k7mp-x3qa-9tzw" (about 62 bits)."""
    return "-".join("".join(secrets.choice(_PASSWORD_ALPHABET) for _ in range(4)) for _ in range(3))


def check_categories(db: Session, slugs: list[str]) -> None:
    wanted = {slug.strip() for slug in slugs if slug and slug.strip()}
    known = set(db.scalars(select(ServiceCategory.slug).where(ServiceCategory.slug.in_(wanted)))) if wanted else set()
    unknown = sorted(wanted - known)
    if unknown:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"Unknown service categories: {', '.join(unknown)}")


def unique_technician_slug(db: Session, name: str) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "technician"
    slug, n = base, 2
    while db.scalar(select(TechnicianProfile.id).where(TechnicianProfile.slug == slug)):
        slug, n = f"{base}-{n}", n + 1
    return slug


def create_technician_profile(
    db: Session, user: User, full_name: str, specialties: list[str], experience_years: int, bio: str | None
) -> TechnicianProfile:
    """A new technician starts unverified; they finish onboarding and an administrator verifies them."""
    profile = TechnicianProfile(
        user_id=user.id,
        slug=unique_technician_slug(db, full_name),
        bio=bio or "",
        years_experience=experience_years,
        category_slugs=specialties,
        service_modes=["In-shop"],
        languages=["English"],
        verification_status=VerificationStatus.PENDING,
        verification_submitted_at=utcnow(),
        verification_note=bio,
        verification_checks=[
            {"label": "Identity match", "passed": False},
            {"label": "Background check", "passed": False},
            {"label": "Certification verified", "passed": False},
        ],
    )
    db.add(profile)
    return profile
