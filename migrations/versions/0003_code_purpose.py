"""email codes: add purpose (email verification or password reset)

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-06 19:00:00

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0003"
down_revision: str | Sequence[str] | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("email_verification_codes") as batch:
        # Existing rows are all email-verification codes.
        batch.add_column(sa.Column("purpose", sa.String(length=24), nullable=False, server_default="verify_email"))


def downgrade() -> None:
    with op.batch_alter_table("email_verification_codes") as batch:
        batch.drop_column("purpose")
