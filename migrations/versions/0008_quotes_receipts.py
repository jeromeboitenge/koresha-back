"""quotes from technicians, and the warranty recorded on each completed repair

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-16 10:00:00

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0008"
down_revision: str | Sequence[str] | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("repair_requests") as batch:
        batch.add_column(sa.Column("quote_cents", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("quote_note", sa.String(500), nullable=False, server_default=""))
        batch.add_column(sa.Column("quote_status", sa.String(16), nullable=True))
        batch.add_column(sa.Column("quote_sent_at", sa.DateTime(timezone=True), nullable=True))
        batch.add_column(sa.Column("quote_responded_at", sa.DateTime(timezone=True), nullable=True))
        batch.add_column(sa.Column("warranty_days", sa.Integer(), nullable=True))
    # Repairs completed before this release get the technician's current warranty.
    op.execute(
        "UPDATE repair_requests SET warranty_days = ("
        "SELECT warranty_days FROM technician_profiles WHERE technician_profiles.id = repair_requests.technician_id"
        ") WHERE status = 'completed'"
    )


def downgrade() -> None:
    with op.batch_alter_table("repair_requests") as batch:
        for column in ("warranty_days", "quote_responded_at", "quote_sent_at", "quote_status", "quote_note", "quote_cents"):
            batch.drop_column(column)
