"""The standard repair categories every Koresha site needs, with or without demo data.

Without them the category lists are empty, customers can't browse services and technicians can't sign
up. They are created at startup if there are none; existing categories are never changed.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import ServiceCategory
from app.services.currency import usd_text_to_rwf, usd_to_rwf

log = logging.getLogger("koresha.categories")

_DATA = Path(__file__).resolve().parent.parent / "seed_data" / "marketplace.json"


def ensure_categories(db: Session) -> int:
    """Add the standard categories (prices in RWF) if there are none (no commit). Returns how many were added."""
    if db.scalar(select(ServiceCategory.id).limit(1)):
        return 0
    categories = json.loads(_DATA.read_text(encoding="utf-8"))["SERVICE_CATEGORIES"]
    for order, c in enumerate(categories):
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
    log.info("Created %d repair categories", len(categories))
    return len(categories)
