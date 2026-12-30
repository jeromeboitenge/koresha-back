"""indexes for common lookups; release bookings and payments of cancelled repairs

Revision ID: 0014
Revises: 0013
Create Date: 2026-12-30 15:00:00

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0014"
down_revision: str | Sequence[str] | None = "0013"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

INDEXES = (
    ("ix_conversations_request_id", "conversations", "request_id"),
    ("ix_repair_requests_created_at", "repair_requests", "created_at"),
    ("ix_repair_requests_completed_at", "repair_requests", "completed_at"),
    ("ix_reviews_customer_id", "reviews", "customer_id"),
    ("ix_disputes_customer_id", "disputes", "customer_id"),
    ("ix_saved_technicians_technician_id", "saved_technicians", "technician_id"),
    ("ix_users_created_at", "users", "created_at"),
)


def upgrade() -> None:
    for name, table, column in INDEXES:
        op.create_index(name, table, [column])
    # Cancelling a repair used to leave its appointments booked and its payment kept. Free the times,
    # and list the payments for the administrators to refund.
    closed = "SELECT id FROM repair_requests WHERE status IN ('cancelled', 'declined')"
    op.execute(sa.text(f"UPDATE appointments SET status = 'cancelled' WHERE status = 'scheduled' AND request_id IN ({closed})"))
    op.execute(sa.text(f"UPDATE payments SET status = 'refund_due' WHERE status = 'succeeded' AND request_id IN ({closed})"))


def downgrade() -> None:
    for name, table, _ in reversed(INDEXES):
        op.drop_index(name, table_name=table)
