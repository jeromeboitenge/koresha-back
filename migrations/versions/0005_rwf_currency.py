"""money: convert stored amounts from US dollars to Rwandan francs

Amounts stay in hundredths of the currency. Existing values (demo data, early test accounts) are
converted at about 1 USD = 1,400 RWF, rounded to the nearest 100 RWF.

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-09 10:00:00

"""

import json
import re
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0005"
down_revision: str | Sequence[str] | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

COLUMNS = (
    ("service_categories", "starting_price_cents"),
    ("technician_services", "price_cents"),
    ("repair_requests", "estimate_cents"),
    ("payouts", "amount_cents"),
)


# Price ranges shown on category pages are text ("$95 – $260"); convert them the same way.
_USD = re.compile(r"\$([\d,]+(?:\.\d+)?)(\s*–\s*)\$([\d,]+(?:\.\d+)?)|\$([\d,]+(?:\.\d+)?)")


def _rwf_text(label: str) -> str:
    def amount(raw: str) -> str:
        return f"{round(float(raw.replace(',', '')) * 14) * 100:,}"

    def swap(m: re.Match) -> str:
        if m[4]:
            return f"RWF {amount(m[4])}"
        return f"RWF {amount(m[1])}{m[2]}{amount(m[3])}"

    return _USD.sub(swap, label)


def upgrade() -> None:
    # USD cents × 14 = RWF; round to the nearest 100 RWF; store as RWF hundredths.
    for table, column in COLUMNS:
        op.execute(f"UPDATE {table} SET {column} = ROUND({column} * 14.0 / 100.0) * 10000")

    bind = op.get_bind()
    for row_id, repairs in bind.execute(sa.text("SELECT id, repairs FROM service_categories")).all():
        items = json.loads(repairs) if isinstance(repairs, str) else repairs
        converted = [{**item, "price": _rwf_text(str(item.get("price", "")))} for item in items or []]
        if converted != items:
            update = sa.text("UPDATE service_categories SET repairs = :repairs WHERE id = :id")
            bind.execute(update.bindparams(sa.bindparam("repairs", type_=sa.JSON)), {"repairs": converted, "id": row_id})


def downgrade() -> None:
    # Amounts go back to dollars; the category price-range text stays in francs (display only).
    for table, column in COLUMNS:
        op.execute(f"UPDATE {table} SET {column} = ROUND({column} / 14.0)")
