"""Periodic work, run by the API's background loop and by the /internal/reminders cron endpoint."""

from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy.orm import Session

from app.core.security import utcnow
from app.services.reminders import send_due_reminders
from app.services.review_requests import send_review_requests
from app.services.stats import refresh_all_stats

STATS_EVERY = timedelta(hours=1)
_last_stats: datetime | None = None


def run_scheduled_jobs(db: Session, now: datetime | None = None) -> dict:
    """Appointment reminders and review requests every run; technician stats at most hourly."""
    global _last_stats
    now = now or utcnow()
    result = {"sent": send_due_reminders(db, now), "reviewRequests": send_review_requests(db, now)}
    if _last_stats is None or now - _last_stats >= STATS_EVERY:
        result["technicianStats"] = refresh_all_stats(db, now)
        _last_stats = now
    return result
