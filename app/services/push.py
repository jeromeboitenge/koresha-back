"""Push notifications to the mobile app, through Expo's push service.

Every in-app notification is also pushed to the person's phones (subject to the same notification
preferences as email). Like emails, pushes are queued on the database session, sent only after the
session commits, and delivered on a background thread. Tokens the service reports as no longer
registered (app uninstalled) are removed.
"""

from __future__ import annotations

import json
import logging
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass

from sqlalchemy import delete, event, select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.enums import AccountStatus, NotificationKind
from app.services import notify_email

log = logging.getLogger("koresha.push")

EXPO_PUSH_URL = "https://exp.host/--/api/v2/push/send"
_OUTBOX = "koresha_push_outbox"
BATCH = 100  # Expo accepts up to 100 messages per request


@dataclass(frozen=True)
class PendingPush:
    user_id: uuid.UUID
    kind: NotificationKind
    title: str
    body: str
    link: str | None


def queue_push(db: Session, push: PendingPush) -> None:
    db.info.setdefault(_OUTBOX, []).append(push)


@event.listens_for(Session, "after_commit")
def _send_after_commit(session: Session) -> None:
    if session.in_nested_transaction():
        return  # only a savepoint: the action itself can still fail
    pending = session.info.pop(_OUTBOX, None)
    if pending:
        # Same background worker (and test hook) as notification emails.
        notify_email.dispatch(lambda: deliver(pending))


@event.listens_for(Session, "after_rollback")
def _discard_after_rollback(session: Session) -> None:
    if session.in_nested_transaction():
        return
    session.info.pop(_OUTBOX, None)


def post_to_expo(messages: list[dict]) -> list[dict]:
    """Send one batch; returns Expo's ticket per message. Replaced in tests."""
    headers = {"Accept": "application/json", "Content-Type": "application/json"}
    token = get_settings().expo_access_token
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(EXPO_PUSH_URL, data=json.dumps(messages).encode(), headers=headers, method="POST")
    with urllib.request.urlopen(request, timeout=10) as response:
        return json.loads(response.read()).get("data", [])


def deliver(pending: list[PendingPush]) -> None:
    """Build and send the pushes in a fresh session (runs on the background thread)."""
    from app.core.db import SessionLocal
    from app.models import PushToken, User

    with SessionLocal() as db:
        messages: list[dict] = []
        for item in pending:
            user = db.get(User, item.user_id)
            if user is None or user.status != AccountStatus.ACTIVE or not notify_email.wants_email(user.preferences, item.kind):
                continue
            for token in db.scalars(select(PushToken.token).where(PushToken.user_id == user.id)):
                messages.append(
                    {
                        "to": token,
                        "title": item.title,
                        "body": item.body,
                        "data": {"link": item.link, "kind": item.kind.value},
                        "sound": "default",
                        "channelId": "default",
                    }
                )
        gone: list[str] = []
        for start in range(0, len(messages), BATCH):
            batch = messages[start : start + BATCH]
            try:
                tickets = post_to_expo(batch)
            except (urllib.error.URLError, TimeoutError, ValueError) as exc:
                log.warning("Push delivery failed: %s", exc)
                continue
            for message, ticket in zip(batch, tickets, strict=False):
                if ticket.get("status") == "error" and (ticket.get("details") or {}).get("error") == "DeviceNotRegistered":
                    gone.append(message["to"])
        if gone:
            db.execute(delete(PushToken).where(PushToken.token.in_(gone)))
            db.commit()
