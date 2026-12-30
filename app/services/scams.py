"""Warns the person receiving a chat message that looks like a common Mobile Money scam.

The message is still delivered: a warning can be wrong, and hiding messages would be worse. "PIN" alone
is not enough, because repairs are full of charging pins and phone lock PINs, and a "MoMo code" is a normal
way to be paid.
"""

import re

SECRET_WARNING = "Never share your Mobile Money PIN or a code sent to your phone. Koresha and your technician will never ask for them."
ADVANCE_WARNING = "Be careful when someone asks for money before the work starts. Agree on the quote in Koresha first."

_MONEY = r"(?:momo|mobile\s*money|mokash|airtel\s*money|mtn)"
_SECRET = re.compile(
    rf"\b{_MONEY}\b.{{0,40}}\bpin\b|\bpin\b.{{0,25}}\b{_MONEY}\b"
    r"|\botp\b|umubare\s+w[’']?\s*ibanga|\b(?:verification|confirmation|one[- ]time)\s+code\b"
    r"|code\s+(?:secret|de\s+(?:vérification|confirmation))",
    re.IGNORECASE | re.DOTALL,
)
_ADVANCE = re.compile(
    r"\b(?:send|pay|transfer)\b.{0,30}\b(?:first|before|in advance|upfront)\b"
    r"|\b(?:ohereza|ishyura)\b.{0,30}\bmbere\b|\bbanza\s+wishyure\b|\b(?:envoyez|payez)\b.{0,30}\b(?:d['’]abord|avant|avance)\b",
    re.IGNORECASE | re.DOTALL,
)


def warning_for(body: str) -> str | None:
    if _SECRET.search(body):
        return SECRET_WARNING
    return ADVANCE_WARNING if _ADVANCE.search(body) else None
