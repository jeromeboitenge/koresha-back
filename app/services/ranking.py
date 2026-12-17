"""How technicians are ranked in the marketplace.

A plain average is unfair to well-reviewed technicians: one 5-star review beats forty reviews
averaging 4.8. Instead each technician starts at the marketplace's average rating, as if they had
PRIOR_REVIEWS ordinary reviews, and moves towards their own average as real reviews arrive (a
Bayesian average, as used by IMDb and many shops). Many good reviews therefore rank first.
"""

import math
from collections.abc import Sequence

from app.schemas import TechnicianCardOut

PRIOR_REVIEWS = 5
DEFAULT_MEAN = 4.0


def marketplace_mean(cards: Sequence[TechnicianCardOut]) -> float:
    """Average rating across every review on the marketplace (technicians weighted by reviews)."""
    reviews = sum(c.review_count for c in cards)
    if not reviews:
        return DEFAULT_MEAN
    return sum(c.rating * c.review_count for c in cards) / reviews


def trusted_rating(rating: float, reviews: int, mean: float) -> float:
    """The rating pulled towards the marketplace mean while there are few reviews."""
    return (PRIOR_REVIEWS * mean + rating * reviews) / (PRIOR_REVIEWS + reviews)


def recommended_score(card: TechnicianCardOut, mean: float) -> float:
    """Trusted rating first; then a bonus for many reviews and completed jobs, verification and
    being available today."""
    return (
        trusted_rating(card.rating, card.review_count, mean)
        + 0.3 * math.log10(card.review_count + 1)
        + 0.15 * math.log10(card.completed_jobs + 1)
        + (1.0 if card.verified else 0.0)
        + (0.25 if card.available_today else 0.0)
    )
