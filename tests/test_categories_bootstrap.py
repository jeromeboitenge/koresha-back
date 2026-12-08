"""A database without demo data still gets the standard repair categories."""

from sqlalchemy import delete, func, select

from app.core.db import SessionLocal
from app.models import ServiceCategory, TechnicianService
from app.services.categories import ensure_categories


def test_categories_are_created_when_missing_and_left_alone_otherwise():
    with SessionLocal() as db:
        assert ensure_categories(db) == 0  # the seeded test database already has them
        before = {c.slug: c.starting_price_cents for c in db.scalars(select(ServiceCategory))}

        db.execute(delete(TechnicianService).where(TechnicianService.category_slug.is_not(None)))
        db.execute(delete(ServiceCategory))
        db.commit()
        assert ensure_categories(db) == len(before)

        rows = db.scalars(select(ServiceCategory).order_by(ServiceCategory.sort_order)).all()
        # Same taxonomy and RWF prices as the demo seed produces.
        assert {c.slug: c.starting_price_cents for c in rows} == before
        assert all(r["price"].startswith("RWF") for c in rows for r in c.repairs)
        assert ensure_categories(db) == 0
        assert db.scalar(select(func.count()).select_from(ServiceCategory)) == len(before)
