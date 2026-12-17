"""Technicians' working hours and the booking slots shown to customers.

Times are in Rwanda (Central Africa Time, UTC+2 all year, no daylight saving), so a fixed offset is
exact and needs no time zone database. Working hours are stored per weekday as ["08:00", "18:00"],
or null when closed; a profile without hours uses DEFAULT_HOURS.
"""

from __future__ import annotations

import re
from datetime import UTC, date, datetime, time, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.enums import AppointmentStatus, RequestStatus
from app.core.security import aware, utcnow
from app.models import Appointment, RepairRequest, TechnicianProfile

RWANDA = timezone(timedelta(hours=2), "CAT")
WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
DEFAULT_HOURS: dict[str, list[str] | None] = {
    "mon": ["08:00", "18:00"],
    "tue": ["08:00", "18:00"],
    "wed": ["08:00", "18:00"],
    "thu": ["08:00", "18:00"],
    "fri": ["08:00", "18:00"],
    "sat": ["09:00", "16:00"],
    "sun": None,
}
SLOT_MINUTES = 60
# Customers need a little notice: the first bookable slot starts at least this long from now.
MIN_NOTICE = timedelta(hours=1)
_HHMM = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


def working_hours(tech: TechnicianProfile) -> dict[str, list[str] | None]:
    return {day: (tech.working_hours or DEFAULT_HOURS).get(day) for day in WEEKDAYS}


def validate_hours(hours: dict[str, list[str] | None]) -> dict[str, list[str] | None]:
    """Normalize a weekly schedule; raise ValueError with a readable message if it's invalid."""
    clean: dict[str, list[str] | None] = {}
    for day in WEEKDAYS:
        window = hours.get(day)
        if not window:
            clean[day] = None
            continue
        if len(window) != 2 or not all(_HHMM.match(t or "") for t in window):
            raise ValueError(f"Use HH:MM times for {day}")
        if window[0] >= window[1]:
            raise ValueError(f"Closing time must be after opening time on {day}")
        clean[day] = [window[0], window[1]]
    if not any(clean.values()):
        raise ValueError("Open on at least one day")
    return clean


def _clock(value: str) -> time:
    hours, minutes = value.split(":")
    return time(int(hours), int(minutes))


def _busy_starts(db: Session, tech: TechnicianProfile, start: datetime, end: datetime) -> list[tuple[datetime, datetime]]:
    """Times already taken: scheduled appointments, and the preferred times of open requests."""
    start, end = start.astimezone(UTC), end.astimezone(UTC)  # stored in UTC
    appointments = db.execute(
        select(Appointment.starts_at, Appointment.duration_minutes)
        .join(RepairRequest, RepairRequest.id == Appointment.request_id)
        .where(
            RepairRequest.technician_id == tech.id,
            Appointment.status == AppointmentStatus.SCHEDULED,
            Appointment.starts_at < end,
            Appointment.starts_at > start - timedelta(days=1),
        )
    ).all()
    preferred = db.scalars(
        select(RepairRequest.preferred_at).where(
            RepairRequest.technician_id == tech.id,
            RepairRequest.status.in_((RequestStatus.PENDING, RequestStatus.ACCEPTED, RequestStatus.IN_PROGRESS)),
            RepairRequest.preferred_at >= start,
            RepairRequest.preferred_at < end,
        )
    ).all()
    busy = [(aware(at), aware(at) + timedelta(minutes=minutes)) for at, minutes in appointments]
    busy += [(aware(at), aware(at) + timedelta(minutes=SLOT_MINUTES)) for at in preferred if at is not None]
    return busy


def availability(db: Session, tech: TechnicianProfile, days: int = 7) -> list[dict]:
    """The next `days` days in Rwanda, each with its hourly slots and whether they're free."""
    now = utcnow()
    today = now.astimezone(RWANDA).date()
    first = datetime.combine(today, time(0), RWANDA)
    busy = _busy_starts(db, tech, first, first + timedelta(days=days))
    hours = working_hours(tech)
    result = []
    for offset in range(days):
        day: date = today + timedelta(days=offset)
        window = hours[WEEKDAYS[day.weekday()]]
        slots = []
        if window:
            slot = datetime.combine(day, _clock(window[0]), RWANDA)
            close = datetime.combine(day, _clock(window[1]), RWANDA)
            while slot + timedelta(minutes=SLOT_MINUTES) <= close:
                slot_end = slot + timedelta(minutes=SLOT_MINUTES)
                free = slot >= now + MIN_NOTICE and not any(b_start < slot_end and b_end > slot for b_start, b_end in busy)
                slots.append({"starts_at": slot, "time": slot.strftime("%H:%M"), "available": free})
                slot = slot_end
        result.append({"date": day, "open": window is not None, "slots": slots})
    return result
