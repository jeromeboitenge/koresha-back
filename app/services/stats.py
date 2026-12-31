"""Trust signals measured from what technicians actually do, not what they type on their profile.

- Response time: median minutes from a new request to the technician's first reply (accepting,
  declining, quoting or writing a message).
- Response rate: the share of requests answered within a day. A request the customer withdrew
  before a day had passed, without a reply, doesn't count either way.
- Reliability: 1 minus the share of accepted jobs that went wrong because of the technician:
  cancelled by them, an appointment they cancelled at the last minute, or a dispute decided
  against them (redo or refund).

Each needs a minimum amount of activity first, so one slow reply doesn't define a new technician.
"""

from __future__ import annotations

import math
from datetime import datetime, timedelta
from statistics import median

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.enums import DisputeOutcome, RequestStatus
from app.core.security import aware, utcnow
from app.models import Appointment, Conversation, Dispute, Message, RepairRequest, RequestUpdate, TechnicianProfile

WINDOW = timedelta(days=180)
ANSWER_WITHIN = timedelta(hours=24)
MIN_RESPONSES = 3  # replies needed before a response time is shown
MIN_JOBS = 3  # accepted jobs needed before reliability counts


def _first_replies(db: Session, tech: TechnicianProfile, reqs: list[RepairRequest]) -> dict:
    """Request id → when the technician first reacted to it."""
    ids = [r.id for r in reqs]
    first: dict = {}

    def keep(request_id, when: datetime | None) -> None:
        if when is not None and (request_id not in first or aware(when) < first[request_id]):
            first[request_id] = aware(when)

    for r in reqs:
        keep(r.id, r.accepted_at)
        keep(r.id, r.quote_sent_at)
    for request_id, when in db.execute(
        select(RequestUpdate.request_id, func.min(RequestUpdate.created_at))
        .where(
            RequestUpdate.request_id.in_(ids),
            RequestUpdate.author_id == tech.user_id,
            RequestUpdate.status.in_((RequestStatus.ACCEPTED, RequestStatus.DECLINED, RequestStatus.CANCELLED)),
        )
        .group_by(RequestUpdate.request_id)
    ):
        keep(request_id, when)
    for request_id, when in db.execute(
        select(Conversation.request_id, func.min(Message.created_at))
        .join(Message, Message.conversation_id == Conversation.id)
        .where(Conversation.request_id.in_(ids), Message.sender_id == tech.user_id)
        .group_by(Conversation.request_id)
    ):
        keep(request_id, when)
    return first


def refresh_technician_stats(db: Session, tech: TechnicianProfile, now: datetime | None = None) -> None:
    """Recompute one technician's response time, response rate and reliability (no commit)."""
    now = now or utcnow()
    since = now - WINDOW
    reqs = list(db.scalars(select(RepairRequest).where(RepairRequest.technician_id == tech.id, RepairRequest.created_at >= since)).unique())
    first = _first_replies(db, tech, reqs) if reqs else {}

    minutes: list[float] = []
    answered = considered = 0
    for r in reqs:
        if r.post_id is not None:
            continue  # born from the technician's own offer: there was no request to answer
        created = aware(r.created_at)
        replied = first.get(r.id)
        if replied is not None:
            minutes.append(max((replied - created).total_seconds() / 60, 0))
            considered += 1
            answered += replied - created <= ANSWER_WITHIN
        else:
            # Unanswered: counts once a day has passed while it was still open to the technician.
            closed = aware(r.cancelled_at) if r.cancelled_at else now
            if closed - created > ANSWER_WITHIN:
                considered += 1
    tech.response_minutes = math.ceil(median(minutes)) if len(minutes) >= MIN_RESPONSES else None
    tech.response_rate = round(answered / considered, 3) if considered >= MIN_RESPONSES else None

    jobs = [r for r in reqs if r.accepted_at is not None]
    if len(jobs) >= MIN_JOBS:
        job_ids = [r.id for r in jobs]
        tech_cancels = db.scalar(
            select(func.count(func.distinct(RequestUpdate.request_id))).where(
                RequestUpdate.request_id.in_(job_ids),
                RequestUpdate.author_id == tech.user_id,
                RequestUpdate.status == RequestStatus.CANCELLED,
            )
        )
        late_cancels = db.scalar(
            select(func.count(Appointment.id)).where(Appointment.request_id.in_(job_ids), Appointment.late_cancel_by_technician.is_(True))
        )
        lost = db.scalar(
            select(func.count(Dispute.id)).where(
                Dispute.request_id.in_(job_ids),
                Dispute.outcome.in_((DisputeOutcome.REDO, DisputeOutcome.REFUND)),
                # Honouring the warranty without being told to is good service, not a failure.
                Dispute.accepted_by_technician.is_(False),
            )
        )
        incidents = (tech_cancels or 0) + (late_cancels or 0) + (lost or 0)
        tech.reliability = round(max(0.0, 1 - incidents / len(jobs)), 3)
    else:
        tech.reliability = None
    tech.stats_updated_at = now


def refresh_all_stats(db: Session, now: datetime | None = None) -> int:
    """Recompute every technician's stats and commit. Run periodically (hourly is plenty)."""
    techs = list(db.scalars(select(TechnicianProfile)).unique())
    for tech in techs:
        refresh_technician_stats(db, tech, now)
    db.commit()
    return len(techs)


def response_label(minutes: int | None) -> str | None:
    """'Within 2 hours' style text for a measured response time."""
    if minutes is None:
        return None
    if minutes <= 60:
        return "Within an hour"
    hours = math.ceil(minutes / 60)
    if hours <= 23:
        return f"Within {hours} hours"
    days = math.ceil(hours / 24)
    return "Within a day" if days == 1 else f"Within {days} days"
