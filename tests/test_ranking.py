"""Technicians with many good reviews rank above those with one perfect review."""

from app.schemas import TechnicianCardOut
from app.services.ranking import marketplace_mean, recommended_score, trusted_rating


def card(slug: str, rating: float, reviews: int, jobs: int = 0, verified: bool = True, today: bool = False):
    return TechnicianCardOut.model_construct(
        id=slug,
        rating=rating,
        review_count=reviews,
        completed_jobs=jobs,
        verified=verified,
        available_today=today,
    )


def ranked(*cards):
    mean = marketplace_mean(cards)
    return [c.id for c in sorted(cards, key=lambda c: recommended_score(c, mean), reverse=True)]


def test_many_good_reviews_beat_one_perfect_review():
    assert ranked(card("new", 5.0, 1), card("proven", 4.7, 40, jobs=45)) == ["proven", "new"]


def test_more_reviews_win_at_the_same_rating():
    assert ranked(card("few", 4.8, 3), card("many", 4.8, 30)) == ["many", "few"]


def test_many_bad_reviews_do_not_win():
    assert ranked(card("good", 4.9, 8), card("poor", 2.5, 60)) == ["good", "poor"]


def test_unreviewed_technicians_start_at_the_marketplace_average():
    mean = marketplace_mean([card("a", 4.5, 10), card("b", 3.5, 10)])
    assert mean == 4.0
    assert trusted_rating(0, 0, mean) == mean


def test_verification_outweighs_a_small_rating_gap():
    assert ranked(card("unverified", 4.8, 10, verified=False), card("verified", 4.6, 10)) == ["verified", "unverified"]
