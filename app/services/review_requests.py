"""Ask customers to rate a repair a day after it is finished: more reviews make the ranking fairer.

Sent once per repair (email, SMS if enabled, and in-app), only while the job is recent, not yet
reviewed and not under an open dispute.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.enums import DisputeStatus, NotificationKind, RequestStatus
from app.core.security import utcnow
from app.models import Dispute, RepairRequest, Review
from app.services.core import notify

log = logging.getLogger("koresha.reviews")

ASK_AFTER = timedelta(days=1)
STOP_AFTER = timedelta(days=14)


def review_link(req: RepairRequest) -> str:
    return f"/customer/dashboard?section=requests&review={req.id}"


def send_review_requests(db: Session, now: datetime | None = None) -> int:
    """Ask for a review of every repair completed 1–14 days ago that has none yet. Commits."""
    now = now or utcnow()
    reviewed = select(Review.request_id).where(Review.request_id.is_not(None))
    disputed = select(Dispute.request_id).where(Dispute.status == DisputeStatus.OPEN)
    due = (
        db.scalars(
            select(RepairRequest).where(
                RepairRequest.status == RequestStatus.COMPLETED,
                RepairRequest.review_requested_at.is_(None),
                RepairRequest.completed_at <= now - ASK_AFTER,
                RepairRequest.completed_at >= now - STOP_AFTER,
                RepairRequest.id.not_in(reviewed),
                RepairRequest.id.not_in(disputed),
            )
        )
        .unique()
        .all()
    )
    for req in due:
        first = req.technician.user.first_name
        notify(
            db,
            req.customer_id,
            NotificationKind.REVIEW,
            f"How did {first} do with your {req.device}?",
            "Rate the repair in a few seconds. Your review helps other customers choose a good technician.",
            review_link(req),
            email=True,
        )
        req.review_requested_at = now
    if due:
        db.commit()
        log.info("Asked for %d review(s)", len(due))
    return len(due)
