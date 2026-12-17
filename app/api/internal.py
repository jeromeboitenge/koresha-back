"""Endpoints for trusted automation (an external scheduler), protected by a shared secret."""

import hmac

from fastapi import APIRouter, Header, HTTPException, status

from app.core.config import get_settings
from app.core.deps import DB
from app.services.jobs import run_scheduled_jobs

router = APIRouter(prefix="/internal", tags=["internal"], include_in_schema=False)


@router.post("/reminders")
def run_reminders(db: DB, x_cron_secret: str = Header(default="")):
    """Send due appointment reminders and review requests, and refresh technician stats.
    Call every ~15 minutes from a scheduler (e.g. cron-job.org)."""
    secret = get_settings().cron_secret
    # Without a configured secret, the endpoint doesn't exist; a wrong secret looks the same.
    if not secret or not hmac.compare_digest(x_cron_secret, secret):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Not found")
    return run_scheduled_jobs(db)
