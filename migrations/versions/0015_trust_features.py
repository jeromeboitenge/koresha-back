"""two-factor sign-in, withdrawal pause after a payout change, reviews held for checking

Revision ID: 0015
Revises: 0014
Create Date: 2026-12-30 18:00:00

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0015"
down_revision: str | Sequence[str] | None = "0014"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("users", sa.Column("two_factor_enabled_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("users", sa.Column("two_factor_nonce", sa.String(32), nullable=True))
    op.add_column("users", sa.Column("two_factor_last_step", sa.BigInteger(), nullable=True))
    op.add_column("users", sa.Column("recovery_codes", sa.JSON(), nullable=False, server_default="[]"))
    op.add_column("technician_profiles", sa.Column("payout_method_changed_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("reviews", sa.Column("held", sa.Boolean(), nullable=False, server_default=sa.false()))


def downgrade() -> None:
    op.drop_column("reviews", "held")
    op.drop_column("technician_profiles", "payout_method_changed_at")
    for column in ("recovery_codes", "two_factor_last_step", "two_factor_nonce", "two_factor_enabled_at"):
        op.drop_column("users", column)
