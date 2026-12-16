"""technicians' working hours

Revision ID: 0011
Revises: 0010
Create Date: 2026-12-16 16:00:00

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0011"
down_revision: str | Sequence[str] | None = "0010"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("technician_profiles") as batch:
        batch.add_column(sa.Column("working_hours", sa.JSON(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("technician_profiles") as batch:
        batch.drop_column("working_hours")
