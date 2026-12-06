"""Email copies of in-app notifications.

`queue_email` records a pending email on the database session. Emails are only sent after that
session commits (so an action that fails never emails anyone) and are delivered on a background
thread (so a slow provider never slows down the request). Each recipient's notification
preferences decide which emails they get; account-critical messages are always sent.
"""

from __future__ import annotations

import html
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


def queue_email(db: Session, email: PendingEmail) -> None:
    db.info.setdefault(_OUTBOX, []).append(email)


@event.listens_for(Session, "after_commit")
def _send_after_commit(session: Session) -> None:
    pending = session.info.pop(_OUTBOX, None)
    if pending:
        dispatch(lambda: deliver(pending))


@event.listens_for(Session, "after_rollback")
def _discard_after_rollback(session: Session) -> None:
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


def deliver(pending: list[PendingEmail]) -> None:
    """Send queued emails in a fresh session (runs on the background thread)."""
    from app.core.db import SessionLocal
    from app.models import User

    if not get_settings().email_enabled and get_settings().is_production:
        return  # Nothing can be sent; the in-app notification still exists.
    with SessionLocal() as db:
        for item in pending:
            user = db.get(User, item.user_id)
            if user is None or user.status != AccountStatus.ACTIVE or not wants_email(user.preferences, item.kind):
                continue
            url = f"{site_url()}{item.link or '/'}"
            title, detail = html.escape(item.title), html.escape(item.detail)
            try:
                send_email(
                    to=user.email,
                    to_name=user.name,
                    subject=item.title,
                    text=(
                        f"Hello {user.first_name},\n\n{item.detail}\n\nOpen Koresha: {url}\n\n"
                        "You can choose which emails you get under Settings → Notifications."
                    ),
                    html=(
                        f"<p>Hello {html.escape(user.first_name)},</p>"
                        f"<p><strong>{title}</strong><br>{detail}</p>"
                        f'<p><a href="{html.escape(url)}" style="display:inline-block;padding:10px 18px;'
                        'background:#4c1d95;color:#fff;border-radius:8px;text-decoration:none">Open Koresha</a></p>'
                        '<p style="color:#6b7280;font-size:12px">You can choose which emails you get under '
                        "Settings → Notifications.</p>"
                    ),
                )
            except EmailDeliveryError:
                log.warning("Notification email to user %s failed", item.user_id)
            except Exception:  # never let one email stop the rest
                log.exception("Unexpected error sending notification email to user %s", item.user_id)
