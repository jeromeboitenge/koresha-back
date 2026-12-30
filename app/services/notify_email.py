"""Email (and SMS) copies of urgent in-app notifications.

Email is a limited resource (Brevo's free plan sends 300 a day), so almost everything stays in
the app's notification bell. Only time-sensitive items are emailed: an appointment happening within
24 hours, or a repair request the customer needs within 24 hours. Account emails (sign-up and
password reset codes) are sent separately by the verification service.

`queue_email` records a pending email on the database session. Emails are only sent after that
session commits (so an action that fails never emails anyone) and are delivered on a background
thread (so a slow provider never slows down the request).
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

from sqlalchemy import event
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.enums import AccountStatus, NotificationKind
from app.services.email import EmailDeliveryError, send_email
from app.services.email_templates import EmailContent, render
from app.services.sms import SmsDeliveryError, compose, send_sms
from app.services.sms import enabled as sms_enabled

log = logging.getLogger("koresha.notify")

# Preference key (see SettingsView) controlling each kind of email; None = always sent.
PREFERENCE_FOR_KIND: dict[NotificationKind, str | None] = {
    NotificationKind.REQUEST: "requestUpdates",
    NotificationKind.REVIEW: "requestUpdates",
    NotificationKind.MESSAGE: "messages",
    NotificationKind.APPOINTMENT: "reminders",
    NotificationKind.VERIFICATION: None,
    NotificationKind.PAYOUT: None,
    NotificationKind.SYSTEM: None,
}
DEFAULT_ON = {"requestUpdates", "messages", "reminders"}

_OUTBOX = "koresha_email_outbox"


@dataclass(frozen=True)
class PendingEmail:
    user_id: uuid.UUID
    kind: NotificationKind
    title: str
    detail: str
    link: str | None
    details: tuple[tuple[str, str], ...] = ()  # label/value rows shown in the email card


def queue_email(db: Session, email: PendingEmail) -> None:
    db.info.setdefault(_OUTBOX, []).append(email)


@event.listens_for(Session, "after_commit")
def _send_after_commit(session: Session) -> None:
    if session.in_nested_transaction():
        return  # only a savepoint: the action itself can still fail
    pending = session.info.pop(_OUTBOX, None)
    if pending:
        dispatch(lambda: deliver(pending))


@event.listens_for(Session, "after_rollback")
def _discard_after_rollback(session: Session) -> None:
    if session.in_nested_transaction():
        return
    session.info.pop(_OUTBOX, None)


_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="koresha-email")


def _submit(job: Callable[[], None]) -> None:
    _executor.submit(job)


# Replaced in tests to run delivery synchronously.
dispatch: Callable[[Callable[[], None]], None] = _submit


def site_url() -> str:
    settings = get_settings()
    origins = settings.cors_origins
    return (origins[0] if origins else "http://localhost:8080").rstrip("/")


def wants_email(preferences: dict | None, kind: NotificationKind) -> bool:
    key = PREFERENCE_FOR_KIND.get(kind)
    if key is None:
        return True
    prefs = preferences or {}
    return bool(prefs.get(key, key in DEFAULT_ON))


def wants_sms(preferences: dict | None) -> bool:
    return bool((preferences or {}).get("sms", True))


def deliver(pending: list[PendingEmail]) -> None:
    """Send queued emails (and SMS) in a fresh session (runs on the background thread)."""
    from app.core.db import SessionLocal
    from app.models import User

    can_email = get_settings().email_enabled or not get_settings().is_production
    if not can_email and not sms_enabled():
        return  # Nothing can be sent; the in-app notification still exists.
    with SessionLocal() as db:
        for item in pending:
            user = db.get(User, item.user_id)
            if user is None or user.status != AccountStatus.ACTIVE or not wants_email(user.preferences, item.kind):
                continue
            if sms_enabled() and user.phone and wants_sms(user.preferences):
                try:
                    send_sms(user.phone, compose(item.title, f"{site_url()}{item.link or '/'}"))
                except SmsDeliveryError as exc:
                    log.warning("SMS to user %s failed: %s", item.user_id, exc)
                except Exception:  # never let one message stop the rest
                    log.exception("Unexpected error sending SMS to user %s", item.user_id)
            if not can_email:
                continue
            email = render(
                EmailContent(
                    subject=item.title,
                    preheader=item.detail,
                    heading=item.title,
                    greeting_name=user.first_name,
                    paragraphs=[item.detail],
                    details=list(item.details),
                    button=("Open Koresha", f"{site_url()}{item.link or '/'}"),
                    reason="You're receiving this because it's time-sensitive. "
                    "Turn these emails off any time in Koresha under Settings → Notifications.",
                ),
                site_url(),
            )
            try:
                send_email(to=user.email, to_name=user.name, subject=email.subject, text=email.text, html=email.html)
            except EmailDeliveryError:
                log.warning("Notification email to user %s failed", item.user_id)
            except Exception:  # never let one email stop the rest
                log.exception("Unexpected error sending notification email to user %s", item.user_id)
