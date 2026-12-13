"""repair confirmation by the customer, and payout processing by administrators

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-13 17:00:00

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0007"
down_revision: str | Sequence[str] | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("repair_requests") as batch:
        batch.add_column(sa.Column("confirmed_at", sa.DateTime(timezone=True), nullable=True))
    with op.batch_alter_table("payouts") as batch:
        batch.add_column(sa.Column("processed_at", sa.DateTime(timezone=True), nullable=True))
        batch.add_column(sa.Column("reference", sa.String(160), nullable=True))
    # Repairs finished before this release were never confirmable: treat them as confirmed so the
    # balances technicians already see don't shrink.
    op.execute("UPDATE repair_requests SET confirmed_at = completed_at WHERE status = 'completed' AND completed_at IS NOT NULL")


def downgrade() -> None:
    with op.batch_alter_table("payouts") as batch:
        batch.drop_column("reference")
        batch.drop_column("processed_at")
    with op.batch_alter_table("repair_requests") as batch:
        batch.drop_column("confirmed_at")
