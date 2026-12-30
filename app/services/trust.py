"""The trust level on a technician's public profile, with the facts behind it.

Levels are fixed rules, not a hidden score, so customers can see why and technicians know what to
improve. Every fact comes from checks by Koresha or from real repairs, never from the technician's text.
"""

from app import schemas as s
from app.core.enums import VerificationStatus
from app.models import TechnicianProfile
from app.services.ranking import DEFAULT_MEAN, trusted_rating
from app.services.samples import bookable


def trust_of(tech: TechnicianProfile) -> s.TrustOut:
    verified = tech.verification_status == VerificationStatus.VERIFIED and bookable(tech.user)
    jobs, reviews = tech.completed_jobs, tech.review_count
    rating = trusted_rating(float(tech.rating_average or 0), reviews, DEFAULT_MEAN)
    reliability, answers = tech.reliability, tech.response_rate

    level = "unverified"
    if verified:
        level = "verified"
        if jobs >= 5 and reviews >= 3 and rating >= 4 and (reliability is None or reliability >= 0.85):
            level = "trusted"
        if level == "trusted" and jobs >= 25 and reviews >= 10 and rating >= 4.4 and (reliability or 0) >= 0.95 and (answers or 0) >= 0.9:
            level = "highly_trusted"

    def percent(value: float | None) -> str:
        return "Not enough repairs yet" if value is None else f"{round(value * 100)}%"

    return s.TrustOut(
        level=level,
        facts=[
            s.TrustFact(key="identity", ok=verified, value="Checked by Koresha" if verified else "Not checked yet"),
            s.TrustFact(key="repairs", ok=jobs >= 5 if jobs else None, value=f"{jobs} completed"),
            s.TrustFact(
                key="reviews",
                ok=rating >= 4 if reviews >= 3 else None,
                value=f"{float(tech.rating_average):.1f} from {reviews}" if reviews else "None yet",
            ),
            s.TrustFact(key="reliability", ok=None if reliability is None else reliability >= 0.85, value=percent(reliability)),
            s.TrustFact(key="answers", ok=None if answers is None else answers >= 0.8, value=percent(answers)),
        ],
    )
