"""Decides whether a public comment on a technician's profile must wait for an administrator.

Phone numbers, links and email addresses pull people into deals Koresha can't protect, and are how
spam and scams spread, so those comments aren't public until an administrator has read them.
"""

from __future__ import annotations

import re

from app.models import User
from app.services.review_checks import same_phone
from app.services.scams import warning_for

_PHONE = re.compile(r"(?<!\d)(?:\+?\s?250[\s.-]?|0)7[2389](?:[\s.-]?\d){7}(?!\d)")
_LINK = re.compile(r"https?://|\bwww\.|\bwa\.me\b|\b[\w-]+\.(?:com|net|org|info|rw|io|me|ly|co|xyz|shop|online)\b", re.IGNORECASE)
_EMAIL = re.compile(r"\b[\w.+-]+@[\w-]+\.\w+")


def reason_to_hold(body: str, author: User, technician: User) -> str | None:
    signs = []
    if _PHONE.search(body):
        signs.append("contains a phone number")
    if _EMAIL.search(body):
        signs.append("contains an email address")
    elif _LINK.search(body):
        signs.append("contains a link")
    if warning_for(body):
        signs.append("looks like a request for money or a secret code")
    if same_phone(author, technician):
        signs.append("author and technician have the same phone number")
    return ("Automatic check: " + "; ".join(signs)) if signs else None
