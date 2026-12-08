"""Money in Rwandan francs (RWF).

Amounts are stored as integers in hundredths of the currency (the *_cents columns), so the storage
format didn't change when the platform moved from US dollars to RWF. RWF is shown without decimals.
"""

from __future__ import annotations

import re

from sqlalchemy import text
from sqlalchemy.orm import Session

CURRENCY = "RWF"

# One-time conversion of amounts created in US dollars (demo data, early test accounts): about
# 1 USD ≈ 1,400 RWF, rounded to the nearest 100 RWF. Technicians set real prices afterwards.
USD_TO_RWF = 1400

# Every stored amount, as (table, column). Keep in sync with migration 0005.
AMOUNT_COLUMNS = (
    ("service_categories", "starting_price_cents"),
    ("technician_services", "price_cents"),
    ("repair_requests", "estimate_cents"),
    ("payouts", "amount_cents"),
)


def convert_usd_amounts_to_rwf(db: Session) -> None:
    """USD hundredths → RWF hundredths: cents × 14 RWF, rounded to the nearest 100 RWF."""
    for table, column in AMOUNT_COLUMNS:
        db.execute(text(f"UPDATE {table} SET {column} = ROUND({column} * {USD_TO_RWF / 100} / 100.0) * 10000"))


_USD_RANGE = re.compile(r"\$([\d,]+(?:\.\d+)?)\s*–\s*\$([\d,]+(?:\.\d+)?)")
_USD = re.compile(r"\$([\d,]+(?:\.\d+)?)")


def usd_to_rwf(amount: float) -> int:
    """A US dollar amount in francs, rounded to the nearest 100 RWF."""
    return round(amount * USD_TO_RWF / 100) * 100


def usd_text_to_rwf(label: str) -> str:
    """'$95 – $260' → 'RWF 133,000 – 364,000'; '$45' → 'RWF 63,000'. Other text is unchanged."""

    def amount(raw: str) -> str:
        return f"{usd_to_rwf(float(raw.replace(',', ''))):,}"

    label = _USD_RANGE.sub(lambda m: f"{CURRENCY} {amount(m[1])} – {amount(m[2])}", label)
    return _USD.sub(lambda m: f"{CURRENCY} {amount(m[1])}", label)


def money_label(value_cents: int, note: str | None = None) -> str:
    """'RWF 63,000' (no decimals: francs aren't divided in practice)."""
    return f"{CURRENCY} {round(value_cents / 100):,}{note or ''}"
