"""Time-sensitive notifications: the only events (besides account codes) that are emailed.

"Urgent" means happening within the next 24 hours. Every scheduled appointment gets one reminder
email to the customer and the technician when it is less than 24 hours away; `reminder_sent_at`
ensures it is sent only once (rescheduling resets it).
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.enums import AppointmentStatus, NotificationKind
from app.core.security import aware, utcnow
from app.models import Appointment, RepairRequest
from app.services.availability import RWANDA
from app.services.core import notify

log = logging.getLogger("koresha.reminders")

URGENT_WINDOW = timedelta(hours=24)


def is_urgent(when: datetime | None, now: datetime | None = None) -> bool:
    """True if `when` is in the future and less than 24 hours away."""
    if when is None:
        return False
    now = now or utcnow()
    return now <= aware(when) <= now + URGENT_WINDOW


def format_when(when: datetime) -> str:
    """In Rwanda time, which is what customers and technicians read on their clocks."""
    return aware(when).astimezone(RWANDA).strftime("%a, %b %d at %H:%M (Kigali time)")


def appointment_details(appt: Appointment) -> tuple[tuple[str, str], ...]:
    req = appt.request
    where = appt.location or (appt.mode.value if appt.mode else req.service_mode.value)
    return (
        ("When", format_when(appt.starts_at)),
        ("Duration", f"{appt.duration_minutes} min"),
        ("Repair", f"{req.device} · {req.service_name}"),
        ("Where", where),
        ("Reference", req.code),
    )


def request_details(req: RepairRequest) -> tuple[tuple[str, str], ...]:
    rows = [("Device", req.device), ("Service", req.service_name), ("Mode", req.service_mode.value)]
    if req.preferred_at:
        rows.insert(0, ("Needed by", format_when(req.preferred_at)))
    rows.append(("Reference", req.code))
    return tuple(rows)


def _links(appt: Appointment) -> dict:
    req = appt.request
    return {
        req.customer_id: "/customer/dashboard?section=appointments",
        req.technician.user_id: "/technician/dashboard?section=schedule",
    }


def send_due_reminders(db: Session, now: datetime | None = None) -> int:
    """Email both parties of every scheduled appointment starting within 24 hours, once. Commits."""
    now = now or utcnow()
    due = db.scalars(
        select(Appointment).where(
            Appointment.status == AppointmentStatus.SCHEDULED,
            Appointment.reminder_sent_at.is_(None),
            Appointment.starts_at > now,
            Appointment.starts_at <= now + URGENT_WINDOW,
        )
    ).all()
    for appt in due:
        req = appt.request
        details = appointment_details(appt)
        for user_id, link in _links(appt).items():
            other = req.technician.user.name if user_id == req.customer_id else req.customer.name
            notify(
                db,
                user_id,
                NotificationKind.APPOINTMENT,
                f"Reminder: {appt.title}",
                f"Your appointment with {other} is coming up {format_when(appt.starts_at)}.",
                link,
                email=True,
                details=details,
            )
        appt.reminder_sent_at = now
    if due:
        db.commit()
        log.info("Sent reminders for %d appointment(s)", len(due))
    return len(due)
