"""Who is typing in which conversation, kept in memory for a few seconds.

Typing is ephemeral, so it isn't stored in the database. With several API processes each keeps its
own view; a missed "typing…" hint is harmless. (Koresha runs a single API process.)
"""

from __future__ import annotations

import threading
import time
import uuid

TYPING_SECONDS = 6
_typing: dict[uuid.UUID, dict[uuid.UUID, float]] = {}
_lock = threading.Lock()


def mark_typing(conversation_id: uuid.UUID, user_id: uuid.UUID) -> None:
    with _lock:
        _typing.setdefault(conversation_id, {})[user_id] = time.monotonic() + TYPING_SECONDS


def stop_typing(conversation_id: uuid.UUID, user_id: uuid.UUID) -> None:
    with _lock:
        _typing.get(conversation_id, {}).pop(user_id, None)


def others_typing(conversation_id: uuid.UUID, user_id: uuid.UUID) -> bool:
    now = time.monotonic()
    with _lock:
        people = _typing.get(conversation_id, {})
        for other, until in list(people.items()):
            if until <= now:
                del people[other]
        if not people:
            _typing.pop(conversation_id, None)
        return any(other != user_id for other in people)
