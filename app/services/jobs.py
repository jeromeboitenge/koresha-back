"""Periodic work, run by the API's background loop and by the /internal/reminders cron endpoint."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.core.security import utcnow
from app.services.claims import escalate_late_claims
from app.services.cleanup import purge_expired
from app.services.job_posts import expire_posts
from app.services.reminders import send_due_reminders
from app.services.renewals import renew_verifications
from app.services.review_requests import send_review_requests
from app.services.settlement import reconcile_payments
from app.services.stats import refresh_all_stats

log = logging.getLogger("koresha.jobs")

STATS_EVERY = timedelta(hours=1)
CLEANUP_EVERY = timedelta(days=1)
_last_stats: datetime | None = None
_last_cleanup: datetime | None = None
_local_lock = threading.Lock()
_PG_LOCK_KEY = 5_607_342_001  # any number, the same in every instance


@contextmanager
def _only_one_run(db: Session) -> Iterator[bool]:
    """Yields False if the jobs are already running, here or in another instance, so nobody is reminded twice."""
    if not _local_lock.acquire(blocking=False):
        yield False
        return
    try:
        engine = db.get_bind().engine
        if engine.dialect.name != "postgresql":
            yield True
            return
        # Held by its own open transaction: the jobs commit several times, and this also works
        # through a connection pooler (Neon's pooled address).
        with engine.connect() as guard, guard.begin():
            yield bool(guard.scalar(text("SELECT pg_try_advisory_xact_lock(:key)"), {"key": _PG_LOCK_KEY}))
    finally:
        _local_lock.release()


def run_scheduled_jobs(db: Session, now: datetime | None = None) -> dict:
    """Payments, reminders and deadlines every run; technician stats hourly; cleanup daily.
    One job failing doesn't stop the others."""
    global _last_stats, _last_cleanup
    now = now or utcnow()
    result: dict = {}
    failed: list[str] = []

    def run(name: str, job: Callable[[Session, datetime], int]) -> bool:
        try:
            result[name] = job(db, now)
            return True
        except Exception:
            db.rollback()
            log.exception("Scheduled job %s failed", name)
            failed.append(name)
            return False

    with _only_one_run(db) as mine:
        if not mine:
            return {"skipped": "already running"}
        run("payments", reconcile_payments)
        run("sent", send_due_reminders)
        run("reviewRequests", send_review_requests)
        run("lateClaims", escalate_late_claims)
        run("expiredPosts", expire_posts)
        run("verifications", renew_verifications)
        if (_last_stats is None or now - _last_stats >= STATS_EVERY) and run("technicianStats", refresh_all_stats):
            _last_stats = now
        if (_last_cleanup is None or now - _last_cleanup >= CLEANUP_EVERY) and run("cleanedUp", purge_expired):
            _last_cleanup = now
    if failed:
        result["failed"] = failed
    return result
