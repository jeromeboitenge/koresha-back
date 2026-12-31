"""Deadlines on reported problems, so a customer never waits for a technician who stays silent."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from app.core.enums import DisputeOutcome, DisputeStatus, NotificationKind
from app.models import Dispute
from app.services.core import claim_due_at, notify, notify_admins


def escalate_late_claims(db: Session, now: datetime) -> int:
    """Tell administrators, once, about each missed deadline. Commits."""
    waiting = db.scalars(
        select(Dispute).where(
            Dispute.escalated_at.is_(None),
            or_(
                and_(Dispute.status == DisputeStatus.OPEN, Dispute.technician_responded_at.is_(None)),
                and_(Dispute.outcome == DisputeOutcome.REDO, Dispute.redone_at.is_(None)),
            ),
        )
    ).unique()
    late = 0
    for d in waiting:
        due = claim_due_at(d)
        if due is None or due > now:
            continue
        late += 1
        d.escalated_at = now
        req = d.request
        what = "hasn't answered" if d.status == DisputeStatus.OPEN else "hasn't finished the free repair"
        notify_admins(
            db,
            NotificationKind.SYSTEM,
            f"{d.code} needs you",
            f"{req.technician.user.name} {what} in time. {req.code} · {req.device}.",
            "/admin/dashboard?section=disputes",
        )
        notify(
            db,
            req.technician.user_id,
            NotificationKind.REQUEST,
            f"You missed the deadline on {d.code}",
            f"{req.code} · {req.device}. Koresha is stepping in; act now to protect your reputation.",
            "/technician/dashboard?section=jobs",
        )
    db.commit()
    return late
