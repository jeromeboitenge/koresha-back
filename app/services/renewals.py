"""Verification lasts a year. Technicians are reminded a month before; when it runs out they lose the
badge (they stay listed as not yet verified) and join the administrators' queue again."""

from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.core.enums import ActivityTone, NotificationKind, VerificationStatus
from app.core.security import aware
from app.models import TechnicianProfile
from app.services.core import log_activity, notify, notify_admins

REMIND_BEFORE = timedelta(days=30)
LINK = "/technician/dashboard?section=profile"


def renew_verifications(db: Session, now: datetime) -> int:
    """Send reminders and end expired verifications. Commits. Returns how many people were told."""
    due = db.scalars(
        select(TechnicianProfile).where(
            TechnicianProfile.verification_status == VerificationStatus.VERIFIED,
            TechnicianProfile.verification_expires_at <= now + REMIND_BEFORE,
            or_(TechnicianProfile.verification_reminded_at.is_(None), TechnicianProfile.verification_expires_at <= now),
        )
    ).unique()
    told = 0
    for tech in due:
        told += 1
        expires = aware(tech.verification_expires_at)
        if expires > now:
            tech.verification_reminded_at = now
            notify(
                db,
                tech.user_id,
                NotificationKind.VERIFICATION,
                "Renew your verification",
                f"Your verified badge ends on {expires:%d %B %Y}. Check your details and ask for a renewal to keep it.",
                LINK,
                email=True,
            )
            continue
        tech.verification_status = VerificationStatus.PENDING
        tech.verification_submitted_at = now
        tech.verified_at = None
        tech.verification_checks = [{**c, "passed": False} for c in tech.verification_checks or []]
        notify(
            db,
            tech.user_id,
            NotificationKind.VERIFICATION,
            "Your verified badge has ended",
            "Koresha checks technicians every year. Yours is waiting for an administrator; you stay listed meanwhile.",
            LINK,
            email=True,
        )
        notify_admins(
            db,
            NotificationKind.VERIFICATION,
            "Verification to renew",
            f"{tech.user.name}'s yearly verification ran out.",
            "/admin/dashboard?section=verifications",
        )
        log_activity(db, "verification.expired", "Verification expired", f"{tech.user.name}'s badge ended.", ActivityTone.AMBER)
    db.commit()
    return told
