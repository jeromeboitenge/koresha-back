"""posted problems with offers, device handover, itemised prices, proof of work, yearly verification,
saved devices, businesses and referrals

Revision ID: 0016
Revises: 0015
Create Date: 2026-12-31 11:00:00

"""

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta

import sqlalchemy as sa
from alembic import op

revision: str = "0016"
down_revision: str | Sequence[str] | None = "0015"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "organizations",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("number", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(length=160), nullable=False),
        sa.Column("tin", sa.String(length=20), nullable=True),
        sa.Column("address", sa.String(length=240), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("number"),
    )
    op.create_table(
        "devices",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("owner_id", sa.Uuid(), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=True),
        sa.Column("name", sa.String(length=160), nullable=False),
        sa.Column("category_slug", sa.String(length=100), nullable=True),
        sa.Column("serial", sa.String(length=80), nullable=False),
        sa.Column("notes", sa.String(length=500), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(["organization_id"], ["organizations.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["owner_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_devices_organization_id", "devices", ["organization_id"], unique=False)
    op.create_index("ix_devices_owner_id", "devices", ["owner_id"], unique=False)
    op.create_table(
        "organization_invites",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("email", sa.String(length=320), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(["organization_id"], ["organizations.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("organization_id", "email", name="uq_organization_invite_email"),
    )
    op.create_index("ix_organization_invites_email", "organization_invites", ["email"], unique=False)
    op.create_table(
        "organization_members",
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("organization_id", sa.Uuid(), nullable=False),
        sa.Column("role", sa.String(length=12), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(["organization_id"], ["organizations.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("user_id"),
    )
    op.create_index("ix_organization_members_organization_id", "organization_members", ["organization_id"], unique=False)
    op.create_table(
        "job_posts",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("number", sa.Integer(), nullable=False),
        sa.Column("customer_id", sa.Uuid(), nullable=False),
        sa.Column("category_slug", sa.String(length=100), nullable=False),
        sa.Column("device", sa.String(length=160), nullable=False),
        sa.Column("issue", sa.Text(), nullable=False),
        sa.Column(
            "service_mode",
            sa.Enum("In-shop", "On-site", "Pickup & drop-off", name="post_service_mode", native_enum=False, length=32),
            nullable=False,
        ),
        sa.Column("area", sa.String(length=160), nullable=False),
        sa.Column("latitude", sa.Float(), nullable=True),
        sa.Column("longitude", sa.Float(), nullable=True),
        sa.Column("preferred_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("contact_name", sa.String(length=160), nullable=False),
        sa.Column("contact", sa.String(length=320), nullable=False),
        sa.Column("photos", sa.JSON(), server_default="[]", nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("device_id", sa.Uuid(), nullable=True),
        sa.Column("organization_id", sa.Uuid(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(["customer_id"], ["users.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["device_id"], ["devices.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["organization_id"], ["organizations.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("number"),
    )
    op.create_index("ix_job_posts_customer_id", "job_posts", ["customer_id"], unique=False)
    op.create_index("ix_job_posts_status_expires", "job_posts", ["status", "expires_at"], unique=False)
    op.create_table(
        "job_offers",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("post_id", sa.Uuid(), nullable=False),
        sa.Column("technician_id", sa.Uuid(), nullable=False),
        sa.Column("amount_cents", sa.Integer(), nullable=False),
        sa.Column("items", sa.JSON(), server_default="[]", nullable=False),
        sa.Column("message", sa.String(length=1000), nullable=False),
        sa.Column("ready_in", sa.String(length=80), nullable=False),
        sa.Column("warranty_days", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("amount_cents > 0", name="ck_job_offer_positive"),
        sa.ForeignKeyConstraint(["post_id"], ["job_posts.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["technician_id"], ["technician_profiles.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("post_id", "technician_id", name="uq_job_offer_technician"),
    )
    op.create_index("ix_job_offers_technician_id", "job_offers", ["technician_id"], unique=False)
    op.create_table(
        "referral_rewards",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("referrer_id", sa.Uuid(), nullable=False),
        sa.Column("referred_id", sa.Uuid(), nullable=False),
        sa.Column("request_id", sa.Uuid(), nullable=True),
        sa.Column("amount_cents", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("reference", sa.String(length=160), nullable=True),
        sa.Column("processed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(["referred_id"], ["users.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["referrer_id"], ["users.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["request_id"], ["repair_requests.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("referred_id"),
    )
    op.create_index("ix_referral_rewards_referrer_id", "referral_rewards", ["referrer_id"], unique=False)
    op.create_index("ix_referral_rewards_status", "referral_rewards", ["status"], unique=False)
    op.create_table(
        "work_samples",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("request_id", sa.Uuid(), nullable=False),
        sa.Column("technician_id", sa.Uuid(), nullable=False),
        sa.Column("before_url", sa.Text(), nullable=False),
        sa.Column("after_url", sa.Text(), nullable=False),
        sa.Column("caption", sa.String(length=200), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(["request_id"], ["repair_requests.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["technician_id"], ["technician_profiles.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("request_id"),
    )
    op.create_index("ix_work_samples_technician_id", "work_samples", ["technician_id"], unique=False)
    op.add_column("disputes", sa.Column("accepted_by_technician", sa.Boolean(), server_default=sa.text("false"), nullable=False))
    op.add_column("disputes", sa.Column("redone_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("disputes", sa.Column("escalated_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("repair_requests", sa.Column("quote_items", sa.JSON(), server_default="[]", nullable=False))
    op.add_column("repair_requests", sa.Column("price_items", sa.JSON(), server_default="[]", nullable=False))
    op.add_column("repair_requests", sa.Column("received_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("repair_requests", sa.Column("returned_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("repair_requests", sa.Column("code_version", sa.Integer(), server_default="0", nullable=False))
    op.add_column("repair_requests", sa.Column("code_failures", sa.Integer(), server_default="0", nullable=False))
    op.add_column("repair_requests", sa.Column("post_id", sa.Uuid(), nullable=True))
    op.add_column("repair_requests", sa.Column("device_id", sa.Uuid(), nullable=True))
    op.add_column("repair_requests", sa.Column("organization_id", sa.Uuid(), nullable=True))
    op.create_index("ix_repair_requests_device_id", "repair_requests", ["device_id"], unique=False)
    op.create_index("ix_repair_requests_organization_id", "repair_requests", ["organization_id"], unique=False)
    op.create_index("ix_repair_requests_post_id", "repair_requests", ["post_id"], unique=False)
    op.create_foreign_key(None, "repair_requests", "devices", ["device_id"], ["id"], ondelete="SET NULL")
    op.create_foreign_key(None, "repair_requests", "job_posts", ["post_id"], ["id"], ondelete="SET NULL")
    op.create_foreign_key(None, "repair_requests", "organizations", ["organization_id"], ["id"], ondelete="SET NULL")
    op.add_column("request_photos", sa.Column("stage", sa.String(length=12), server_default="", nullable=False))
    op.add_column("technician_profiles", sa.Column("verification_expires_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("technician_profiles", sa.Column("verification_reminded_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("technician_profiles", sa.Column("renewal_requested_at", sa.DateTime(timezone=True), nullable=True))
    op.create_index("ix_technician_profiles_verification_expires_at", "technician_profiles", ["verification_expires_at"], unique=False)
    op.add_column("users", sa.Column("referral_code", sa.String(length=16), nullable=True))
    op.add_column("users", sa.Column("referred_by_id", sa.Uuid(), nullable=True))
    op.create_index("ix_users_referred_by_id", "users", ["referred_by_id"], unique=False)
    op.create_unique_constraint(None, "users", ["referral_code"])
    op.create_foreign_key(None, "users", "users", ["referred_by_id"], ["id"], ondelete="SET NULL")
    _backfill()


def _backfill() -> None:
    conn = op.get_bind()
    # Second repairs decided before this version have no completion date: treat them as done.
    conn.execute(sa.text("UPDATE disputes SET redone_at = resolved_at WHERE outcome = 'redo'"))
    # Technicians verified before yearly checks existed keep the badge for a year, and at least 60 more days.
    techs = sa.table(
        "technician_profiles",
        sa.column("id", sa.Uuid()),
        sa.column("user_id", sa.Uuid()),
        sa.column("verification_status", sa.String()),
        sa.column("verified_at", sa.DateTime(timezone=True)),
        sa.column("verification_expires_at", sa.DateTime(timezone=True)),
    )
    users = sa.table("users", sa.column("id", sa.Uuid()), sa.column("email", sa.String()))
    now = datetime.now(UTC)
    rows = conn.execute(
        sa.select(techs.c.id, techs.c.verified_at)
        .join(users, users.c.id == techs.c.user_id)
        .where(techs.c.verification_status == "verified", ~sa.func.lower(users.c.email).like("%@demo.koresha"))
    ).all()
    for tech_id, verified_at in rows:
        since = verified_at or now
        since = since if since.tzinfo else since.replace(tzinfo=UTC)
        expires = max(since + timedelta(days=365), now + timedelta(days=60))
        conn.execute(sa.update(techs).where(techs.c.id == tech_id).values(verification_expires_at=expires))


def downgrade() -> None:
    op.drop_index("ix_users_referred_by_id", table_name="users")
    op.drop_column("users", "referred_by_id")
    op.drop_column("users", "referral_code")
    op.drop_index("ix_technician_profiles_verification_expires_at", table_name="technician_profiles")
    op.drop_column("technician_profiles", "renewal_requested_at")
    op.drop_column("technician_profiles", "verification_reminded_at")
    op.drop_column("technician_profiles", "verification_expires_at")
    op.drop_column("request_photos", "stage")
    op.drop_index("ix_repair_requests_post_id", table_name="repair_requests")
    op.drop_index("ix_repair_requests_organization_id", table_name="repair_requests")
    op.drop_index("ix_repair_requests_device_id", table_name="repair_requests")
    op.drop_column("repair_requests", "organization_id")
    op.drop_column("repair_requests", "device_id")
    op.drop_column("repair_requests", "post_id")
    op.drop_column("repair_requests", "code_failures")
    op.drop_column("repair_requests", "code_version")
    op.drop_column("repair_requests", "returned_at")
    op.drop_column("repair_requests", "received_at")
    op.drop_column("repair_requests", "price_items")
    op.drop_column("repair_requests", "quote_items")
    op.drop_column("disputes", "escalated_at")
    op.drop_column("disputes", "redone_at")
    op.drop_column("disputes", "accepted_by_technician")
    op.drop_index("ix_work_samples_technician_id", table_name="work_samples")
    op.drop_table("work_samples")
    op.drop_index("ix_referral_rewards_status", table_name="referral_rewards")
    op.drop_index("ix_referral_rewards_referrer_id", table_name="referral_rewards")
    op.drop_table("referral_rewards")
    op.drop_index("ix_job_offers_technician_id", table_name="job_offers")
    op.drop_table("job_offers")
    op.drop_index("ix_job_posts_status_expires", table_name="job_posts")
    op.drop_index("ix_job_posts_customer_id", table_name="job_posts")
    op.drop_table("job_posts")
    op.drop_index("ix_organization_members_organization_id", table_name="organization_members")
    op.drop_table("organization_members")
    op.drop_index("ix_organization_invites_email", table_name="organization_invites")
    op.drop_table("organization_invites")
    op.drop_index("ix_devices_owner_id", table_name="devices")
    op.drop_index("ix_devices_organization_id", table_name="devices")
    op.drop_table("devices")
    op.drop_table("organizations")
