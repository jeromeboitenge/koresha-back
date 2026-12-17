"""review requests, grouped quotes, response and reliability stats, service area, review photos

Revision ID: 0013
Revises: 0012
Create Date: 2026-12-17 18:00:00

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0013"
down_revision: str | Sequence[str] | None = "0012"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("technician_profiles") as batch:
        batch.add_column(sa.Column("service_radius_km", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("response_minutes", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("response_rate", sa.Float(), nullable=True))
        batch.add_column(sa.Column("reliability", sa.Float(), nullable=True))
        batch.add_column(sa.Column("stats_updated_at", sa.DateTime(timezone=True), nullable=True))
    with op.batch_alter_table("repair_requests") as batch:
        batch.add_column(sa.Column("group_id", sa.Uuid(), nullable=True))
        batch.add_column(sa.Column("review_requested_at", sa.DateTime(timezone=True), nullable=True))
        batch.create_index("ix_repair_requests_group_id", ["group_id"])
    with op.batch_alter_table("appointments") as batch:
        batch.add_column(sa.Column("late_cancel_by_technician", sa.Boolean(), nullable=False, server_default=sa.false()))
    with op.batch_alter_table("reviews") as batch:
        batch.add_column(sa.Column("photos", sa.JSON(), nullable=False, server_default="[]"))


def downgrade() -> None:
    with op.batch_alter_table("reviews") as batch:
        batch.drop_column("photos")
    with op.batch_alter_table("appointments") as batch:
        batch.drop_column("late_cancel_by_technician")
    with op.batch_alter_table("repair_requests") as batch:
        batch.drop_index("ix_repair_requests_group_id")
        batch.drop_column("review_requested_at")
        batch.drop_column("group_id")
    with op.batch_alter_table("technician_profiles") as batch:
        for column in ("stats_updated_at", "reliability", "response_rate", "response_minutes", "service_radius_km"):
            batch.drop_column(column)
