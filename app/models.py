from __future__ import annotations

import uuid
from datetime import datetime, timedelta

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Enum,
    Float,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    false,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.db import Base
from app.core.enums import (
    AccountStatus,
    ActivityTone,
    AppointmentStatus,
    NotificationKind,
    PayoutStatus,
    ReportStatus,
    RequestStatus,
    ReviewStatus,
    ServiceMode,
    UserRole,
    VerificationStatus,
)


def new_id() -> uuid.UUID:
    return uuid.uuid4()


def enum_type(enum_cls, name: str):
    return Enum(
        enum_cls,
        name=name,
        values_callable=lambda values: [item.value for item in values],
        native_enum=False,
        validate_strings=True,
        length=32,
    )


def created_col() -> Mapped[datetime]:
    return mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class TimestampMixin:
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)


# --------------------------------------------------------------------------- users


class User(TimestampMixin, Base):
    __tablename__ = "users"
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    email: Mapped[str] = mapped_column(String(320), unique=True, index=True, nullable=False)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    first_name: Mapped[str] = mapped_column(String(80), nullable=False)
    last_name: Mapped[str] = mapped_column(String(80), nullable=False)
    phone: Mapped[str | None] = mapped_column(String(32))
    role: Mapped[UserRole] = mapped_column(enum_type(UserRole, "user_role"), nullable=False, index=True)
    status: Mapped[AccountStatus] = mapped_column(enum_type(AccountStatus, "account_status"), nullable=False, default=AccountStatus.ACTIVE)
    city: Mapped[str | None] = mapped_column(String(100))
    # Text: holds a Cloudinary URL, or an inline data URL when no image host is configured (dev).
    avatar_url: Mapped[str | None] = mapped_column(Text)
    email_verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    preferences: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Set when the person deleted their account: personal data is erased and the row is kept only so
    # the other side of past repairs, messages and reviews still makes sense ("Deleted user").
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status_reason: Mapped[str | None] = mapped_column(String(1000))
    # Two-factor sign-in (app.services.two_factor). The nonce is set during setup, before it is on.
    two_factor_enabled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    two_factor_nonce: Mapped[str | None] = mapped_column(String(32))
    two_factor_last_step: Mapped[int | None] = mapped_column(BigInteger)
    recovery_codes: Mapped[list] = mapped_column(JSON, nullable=False, default=list, server_default="[]")
    # Inviting others (app.services.referrals). The code is created the first time it is needed.
    referral_code: Mapped[str | None] = mapped_column(String(16), unique=True)
    referred_by_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("users.id", ondelete="SET NULL"), index=True)

    technician: Mapped[TechnicianProfile | None] = relationship(back_populates="user", uselist=False)

    __table_args__ = (Index("ix_users_created_at", "created_at"),)

    @property
    def name(self) -> str:
        return f"{self.first_name} {self.last_name}".strip()

    @property
    def initials(self) -> str:
        return "".join(part[0] for part in self.name.split()[:2]).upper()

    @property
    def email_verified(self) -> bool:
        return self.email_verified_at is not None


class UserSession(Base):
    __tablename__ = "user_sessions"
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    user_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    user_agent: Mapped[str | None] = mapped_column(String(500))
    ip_address: Mapped[str | None] = mapped_column(String(64))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = created_col()
    last_used_at: Mapped[datetime] = created_col()


class RefreshToken(Base):
    __tablename__ = "refresh_tokens"
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    session_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("user_sessions.id", ondelete="CASCADE"), nullable=False, index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = created_col()


class CodePurpose:
    VERIFY_EMAIL = "verify_email"
    RESET_PASSWORD = "reset_password"


class PushToken(Base):
    """An Expo push token for one installation of the mobile app."""

    __tablename__ = "push_tokens"
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    user_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    token: Mapped[str] = mapped_column(String(255), unique=True, nullable=False)
    platform: Mapped[str] = mapped_column(String(16), nullable=False)
    created_at: Mapped[datetime] = created_col()
    last_seen_at: Mapped[datetime] = created_col()


class EmailVerificationCode(Base):
    """Six-digit code emailed to the user. Only the hash is stored; a new code replaces older ones of the
    same purpose, so an email-verification code can never reset a password and vice versa."""

    __tablename__ = "email_verification_codes"
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    user_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    purpose: Mapped[str] = mapped_column(String(24), nullable=False, default=CodePurpose.VERIFY_EMAIL)
    code_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = created_col()


class PasswordResetToken(Base):
    __tablename__ = "password_reset_tokens"
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    user_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = created_col()


# ---------------------------------------------------------------------- catalogue


class ServiceCategory(TimestampMixin, Base):
    __tablename__ = "service_categories"
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    slug: Mapped[str] = mapped_column(String(100), unique=True, nullable=False)
    name: Mapped[str] = mapped_column(String(140), nullable=False)
    short_name: Mapped[str] = mapped_column(String(80), nullable=False)
    description: Mapped[str] = mapped_column(String(800), nullable=False, default="")
    starting_price_cents: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    turnaround: Mapped[str] = mapped_column(String(80), nullable=False, default="")
    common_fixes: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    repairs: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    popular_devices: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)


class TechnicianProfile(TimestampMixin, Base):
    __tablename__ = "technician_profiles"
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    user_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("users.id", ondelete="CASCADE"), unique=True, nullable=False)
    slug: Mapped[str] = mapped_column(String(180), unique=True, nullable=False)
    title: Mapped[str] = mapped_column(String(160), nullable=False, default="Electronics Repair Technician")
    business_name: Mapped[str | None] = mapped_column(String(160))
    specialization: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    bio: Mapped[str] = mapped_column(Text, nullable=False, default="")
    years_experience: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    category_slugs: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    skills: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    languages: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    certifications: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    service_modes: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    response_time: Mapped[str] = mapped_column(String(60), nullable=False, default="Within a few hours")
    warranty_days: Mapped[int] = mapped_column(Integer, nullable=False, default=30)
    available_today: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    instant_booking: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    next_available: Mapped[str] = mapped_column(String(80), nullable=False, default="Tomorrow")
    # {"mon": ["08:00", "18:00"], ..., "sun": null} in Rwanda time; null uses the default hours.
    working_hours: Mapped[dict | None] = mapped_column(JSON)
    rating_average: Mapped[float] = mapped_column(Numeric(3, 2), nullable=False, default=0)
    review_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    completed_jobs: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    verification_status: Mapped[VerificationStatus] = mapped_column(
        enum_type(VerificationStatus, "verification_status"), nullable=False, default=VerificationStatus.PENDING
    )
    verification_note: Mapped[str | None] = mapped_column(String(1000))
    verification_documents: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    verification_checks: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    verification_submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Checks are repeated every year (app.services.renewals). Null = no expiry (sample profiles).
    verification_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    verification_reminded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    renewal_requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    payout_method: Mapped[str | None] = mapped_column(String(120))
    payout_method_changed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    latitude: Mapped[float | None] = mapped_column(Float)
    longitude: Mapped[float | None] = mapped_column(Float)
    location_accuracy_m: Mapped[float | None] = mapped_column(Float)
    location_recorded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # How far the technician travels for on-site visits and pickups (km); null = not stated.
    service_radius_km: Mapped[int | None] = mapped_column(Integer)
    # Measured from real activity by app.services.stats (null until there is enough of it):
    # median minutes to first reply, share of requests answered within a day, and reliability
    # (1 minus the share of accepted jobs that ended in a technician cancellation, a late
    # appointment cancellation or a lost dispute).
    response_minutes: Mapped[int | None] = mapped_column(Integer)
    response_rate: Mapped[float | None] = mapped_column(Float)
    reliability: Mapped[float | None] = mapped_column(Float)
    stats_updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    user: Mapped[User] = relationship(back_populates="technician", lazy="joined")
    services: Mapped[list[TechnicianService]] = relationship(
        back_populates="technician", order_by="TechnicianService.sort_order", cascade="all, delete-orphan"
    )

    __table_args__ = (Index("ix_technicians_search", "verification_status", "available_today", "rating_average"),)

    @property
    def has_location(self) -> bool:
        return self.latitude is not None and self.longitude is not None

    @property
    def onboarding_complete(self) -> bool:
        """Email confirmed, photo uploaded and workplace located: required before an admin can approve."""
        return self.user.email_verified and bool(self.user.avatar_url) and self.has_location


class TechnicianService(TimestampMixin, Base):
    __tablename__ = "technician_services"
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    technician_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("technician_profiles.id", ondelete="CASCADE"), nullable=False, index=True
    )
    category_slug: Mapped[str | None] = mapped_column(String(100))
    name: Mapped[str] = mapped_column(String(160), nullable=False)
    price_cents: Mapped[int] = mapped_column(Integer, nullable=False)
    price_note: Mapped[str | None] = mapped_column(String(20))
    duration: Mapped[str] = mapped_column(String(60), nullable=False)
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    technician: Mapped[TechnicianProfile] = relationship(back_populates="services")

    __table_args__ = (CheckConstraint("price_cents >= 0", name="ck_service_price_positive"),)


class SavedTechnician(Base):
    __tablename__ = "saved_technicians"
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    customer_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    technician_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("technician_profiles.id", ondelete="CASCADE"), nullable=False, index=True
    )
    created_at: Mapped[datetime] = created_col()

    __table_args__ = (UniqueConstraint("customer_id", "technician_id", name="uq_saved_technician"),)


# ----------------------------------------------------------------------- requests


class RepairRequest(TimestampMixin, Base):
    __tablename__ = "repair_requests"
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    number: Mapped[int] = mapped_column(Integer, unique=True, nullable=False)
    customer_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("users.id", ondelete="RESTRICT"), nullable=False)
    technician_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("technician_profiles.id", ondelete="RESTRICT"), nullable=False)
    service_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("technician_services.id", ondelete="SET NULL"))
    service_name: Mapped[str] = mapped_column(String(160), nullable=False)
    category_slug: Mapped[str] = mapped_column(String(100), nullable=False)
    device: Mapped[str] = mapped_column(String(160), nullable=False)
    issue: Mapped[str] = mapped_column(Text, nullable=False)
    service_mode: Mapped[ServiceMode] = mapped_column(enum_type(ServiceMode, "service_mode"), nullable=False)
    location: Mapped[str] = mapped_column(String(160), nullable=False)
    preferred_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    contact_name: Mapped[str] = mapped_column(String(160), nullable=False)
    contact: Mapped[str] = mapped_column(String(320), nullable=False)
    estimate_cents: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    status: Mapped[RequestStatus] = mapped_column(
        enum_type(RequestStatus, "request_status"), nullable=False, default=RequestStatus.PENDING, index=True
    )
    step: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # The customer confirmed the finished repair (or it was confirmed automatically after a few days).
    # Only confirmed jobs count towards the technician's withdrawable balance.
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # A price the technician proposes after looking at the device (QuoteStatus). Once the customer
    # accepts it, it becomes the price of the job (estimate_cents).
    quote_cents: Mapped[int | None] = mapped_column(Integer)
    quote_note: Mapped[str] = mapped_column(String(500), nullable=False, default="")
    quote_status: Mapped[str | None] = mapped_column(String(16))
    quote_sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    quote_responded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # The technician's warranty when the job was completed, so later profile changes don't alter it.
    warranty_days: Mapped[int | None] = mapped_column(Integer)
    # The quote's lines (labour, parts, other), and the lines of the price that was agreed.
    # [{"kind": "part", "label": "Screen", "amountCents": 100, "partType": "original"}]
    quote_items: Mapped[list] = mapped_column(JSON, nullable=False, default=list, server_default="[]")
    price_items: Mapped[list] = mapped_column(JSON, nullable=False, default=list, server_default="[]")
    # Handing the device over and back (app.services.handover). The codes are derived, never stored.
    received_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    returned_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    code_version: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    code_failures: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    # Where the request came from: a posted problem, one of the customer's saved devices, their business.
    post_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("job_posts.id", ondelete="SET NULL"), index=True)
    device_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("devices.id", ondelete="SET NULL"), index=True)
    organization_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("organizations.id", ondelete="SET NULL"), index=True)
    # Requests sent together to several technicians to compare quotes share a group id.
    group_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, index=True)
    # When the customer was asked to review the finished repair (sent once).
    review_requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    customer: Mapped[User] = relationship(foreign_keys=[customer_id], lazy="joined")
    technician: Mapped[TechnicianProfile] = relationship(foreign_keys=[technician_id], lazy="joined")
    updates: Mapped[list[RequestUpdate]] = relationship(order_by="desc(RequestUpdate.created_at)", cascade="all, delete-orphan")
    photos: Mapped[list[RequestPhoto]] = relationship(order_by="RequestPhoto.created_at", cascade="all, delete-orphan", lazy="selectin")

    @property
    def code(self) -> str:
        return f"REQ-{self.number}"

    @property
    def receipt_number(self) -> str:
        return f"RCT-{self.number}"

    @property
    def warranty_until(self) -> datetime | None:
        if self.completed_at is None or not self.warranty_days:
            return None
        return self.completed_at + timedelta(days=self.warranty_days)

    __table_args__ = (
        Index("ix_requests_customer_created", "customer_id", "created_at"),
        Index("ix_requests_technician_status", "technician_id", "status", "created_at"),
        Index("ix_repair_requests_created_at", "created_at"),
        Index("ix_repair_requests_completed_at", "completed_at"),
        CheckConstraint("step >= 0 AND step <= 5", name="ck_request_step_range"),
    )


class RequestUpdate(Base):
    __tablename__ = "request_updates"
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    request_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("repair_requests.id", ondelete="CASCADE"), nullable=False, index=True)
    author_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("users.id", ondelete="SET NULL"))
    text: Mapped[str] = mapped_column(String(1000), nullable=False)
    status: Mapped[RequestStatus | None] = mapped_column(enum_type(RequestStatus, "update_status"))
    created_at: Mapped[datetime] = created_col()


class RequestPhoto(Base):
    """A photo of the device: the customer's when asking for help, the technician's during the repair."""

    __tablename__ = "request_photos"
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    request_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("repair_requests.id", ondelete="CASCADE"), nullable=False, index=True)
    author_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("users.id", ondelete="SET NULL"))
    url: Mapped[str] = mapped_column(Text, nullable=False)
    # "received" or "returned": the device's condition when it changed hands. Empty = an ordinary photo.
    stage: Mapped[str] = mapped_column(String(12), nullable=False, default="", server_default="")
    created_at: Mapped[datetime] = created_col()


class Dispute(TimestampMixin, Base):
    """A customer's complaint about a completed repair (before confirming it, or under warranty).

    Stored as text columns (DisputeReason, DisputeStatus, DisputeOutcome). While open, the job's amount
    stays out of the technician's available balance; an administrator decides the outcome.
    """

    __tablename__ = "disputes"
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    number: Mapped[int] = mapped_column(Integer, unique=True, nullable=False)
    request_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("repair_requests.id", ondelete="CASCADE"), nullable=False, index=True)
    customer_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    reason: Mapped[str] = mapped_column(String(32), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="open", index=True)
    outcome: Mapped[str | None] = mapped_column(String(16))
    technician_response: Mapped[str] = mapped_column(Text, nullable=False, default="")
    technician_responded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    resolution_note: Mapped[str] = mapped_column(Text, nullable=False, default="")
    resolved_by_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("users.id", ondelete="SET NULL"))
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # The technician agreed to repair it again without waiting for an administrator.
    accepted_by_technician: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=false())
    # The free second repair (outcome "redo") is finished.
    redone_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Administrators were told that the technician missed the deadline to answer or to repair.
    escalated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    request: Mapped[RepairRequest] = relationship(lazy="joined")

    @property
    def code(self) -> str:
        return f"DSP-{self.number}"


class Appointment(TimestampMixin, Base):
    __tablename__ = "appointments"
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    request_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("repair_requests.id", ondelete="CASCADE"), nullable=False, index=True)
    title: Mapped[str] = mapped_column(String(160), nullable=False)
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    duration_minutes: Mapped[int] = mapped_column(Integer, nullable=False, default=60)
    location: Mapped[str] = mapped_column(String(240), nullable=False, default="")
    mode: Mapped[ServiceMode] = mapped_column(enum_type(ServiceMode, "appointment_mode"), nullable=False)
    status: Mapped[AppointmentStatus] = mapped_column(
        enum_type(AppointmentStatus, "appointment_status"), nullable=False, default=AppointmentStatus.SCHEDULED
    )
    created_by_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("users.id", ondelete="SET NULL"))
    # Set once the "within 24 hours" email has gone out, so each appointment is reminded only once.
    reminder_sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # The technician cancelled it less than 24 hours before it started (counts against reliability).
    late_cancel_by_technician: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    request: Mapped[RepairRequest] = relationship(lazy="joined")


# ---------------------------------------------------------------------- messaging


class Conversation(TimestampMixin, Base):
    __tablename__ = "conversations"
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    customer_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    technician_user_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    request_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("repair_requests.id", ondelete="SET NULL"), index=True)
    last_message_at: Mapped[datetime] = created_col()

    customer: Mapped[User] = relationship(foreign_keys=[customer_id], lazy="joined")
    technician_user: Mapped[User] = relationship(foreign_keys=[technician_user_id], lazy="joined")
    request: Mapped[RepairRequest | None] = relationship(lazy="joined")

    __table_args__ = (UniqueConstraint("customer_id", "technician_user_id", "request_id", name="uq_conversation"),)


class Message(Base):
    __tablename__ = "messages"
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    conversation_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("conversations.id", ondelete="CASCADE"), nullable=False)
    sender_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    body: Mapped[str] = mapped_column(String(5000), nullable=False)
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = created_col()

    __table_args__ = (Index("ix_messages_conversation_created", "conversation_id", "created_at"),)


class Notification(Base):
    __tablename__ = "notifications"
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    user_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    kind: Mapped[NotificationKind] = mapped_column(enum_type(NotificationKind, "notification_kind"), nullable=False)
    title: Mapped[str] = mapped_column(String(180), nullable=False)
    detail: Mapped[str] = mapped_column(String(1000), nullable=False)
    link: Mapped[str | None] = mapped_column(String(200))
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = created_col()

    __table_args__ = (Index("ix_notifications_user_created", "user_id", "created_at"),)


# ------------------------------------------------------------------------ reviews


class Review(TimestampMixin, Base):
    __tablename__ = "reviews"
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    request_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("repair_requests.id", ondelete="SET NULL"), unique=True)
    customer_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    technician_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("technician_profiles.id", ondelete="CASCADE"), nullable=False)
    device: Mapped[str] = mapped_column(String(160), nullable=False, default="")
    rating: Mapped[int] = mapped_column(Integer, nullable=False)
    comment: Mapped[str] = mapped_column(String(3000), nullable=False, default="")
    reply: Mapped[str | None] = mapped_column(String(2000))
    replied_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[ReviewStatus] = mapped_column(enum_type(ReviewStatus, "review_status"), nullable=False, default=ReviewStatus.VISIBLE)
    flag_reason: Mapped[str | None] = mapped_column(String(300))
    # Waiting for an administrator (app.services.review_checks): not public and not in the rating.
    held: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=false())
    # Last time the customer changed the stars or the text; shown publicly.
    edited_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Up to three photo URLs of the repaired device, added by the reviewer.
    photos: Mapped[list] = mapped_column(JSON, nullable=False, default=list)

    customer: Mapped[User] = relationship(lazy="joined")
    technician: Mapped[TechnicianProfile] = relationship(lazy="joined")

    __table_args__ = (
        Index("ix_reviews_technician_created", "technician_id", "created_at"),
        Index("ix_reviews_customer_id", "customer_id"),
        CheckConstraint("rating >= 1 AND rating <= 5", name="ck_review_rating_range"),
    )


class TechnicianComment(TimestampMixin, Base):
    """A public comment on a technician's profile by any signed-in customer. No stars: only reviews
    of finished repairs change the rating."""

    __tablename__ = "technician_comments"
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    technician_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("technician_profiles.id", ondelete="CASCADE"), nullable=False)
    author_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    body: Mapped[str] = mapped_column(String(1000), nullable=False)
    reply: Mapped[str | None] = mapped_column(String(2000))
    replied_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[ReviewStatus] = mapped_column(enum_type(ReviewStatus, "review_status"), nullable=False, default=ReviewStatus.VISIBLE)
    flag_reason: Mapped[str | None] = mapped_column(String(300))
    # Waiting for an administrator (app.services.comment_checks): only its author sees it.
    held: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=false())

    author: Mapped[User] = relationship(lazy="joined")
    technician: Mapped[TechnicianProfile] = relationship(lazy="joined")

    __table_args__ = (
        Index("ix_technician_comments_technician_created", "technician_id", "created_at"),
        Index("ix_technician_comments_author_id", "author_id"),
    )


class Report(TimestampMixin, Base):
    __tablename__ = "reports"
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    reporter_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    target: Mapped[str] = mapped_column(String(200), nullable=False)
    reason: Mapped[str] = mapped_column(String(200), nullable=False)
    details: Mapped[str] = mapped_column(String(5000), nullable=False)
    request_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("repair_requests.id", ondelete="SET NULL"))
    status: Mapped[ReportStatus] = mapped_column(
        enum_type(ReportStatus, "report_status"), nullable=False, default=ReportStatus.OPEN, index=True
    )
    resolution: Mapped[str | None] = mapped_column(String(2000))

    reporter: Mapped[User] = relationship(lazy="joined")


# ------------------------------------------------------------------------ payouts


class Payout(Base):
    __tablename__ = "payouts"
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    number: Mapped[int] = mapped_column(Integer, unique=True, nullable=False)
    technician_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("technician_profiles.id", ondelete="CASCADE"), nullable=False, index=True
    )
    amount_cents: Mapped[int] = mapped_column(Integer, nullable=False)
    jobs: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    method: Mapped[str] = mapped_column(String(120), nullable=False)
    status: Mapped[PayoutStatus] = mapped_column(enum_type(PayoutStatus, "payout_status"), nullable=False, default=PayoutStatus.PENDING)
    created_at: Mapped[datetime] = created_col()
    # Filled in by the administrator who settles it: when, and the transfer reference (or why it was rejected).
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reference: Mapped[str | None] = mapped_column(String(160))

    technician: Mapped[TechnicianProfile] = relationship(lazy="joined")

    __table_args__ = (CheckConstraint("amount_cents > 0", name="ck_payout_positive"),)


class Payment(TimestampMixin, Base):
    """A customer's Mobile Money payment for a repair (status: PaymentStatus, stored as text)."""

    __tablename__ = "payments"
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    number: Mapped[int] = mapped_column(Integer, unique=True, nullable=False)
    request_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("repair_requests.id", ondelete="CASCADE"), nullable=False, index=True)
    customer_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    amount_cents: Mapped[int] = mapped_column(Integer, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False, default="RWF")
    provider: Mapped[str] = mapped_column(String(20), nullable=False)
    phone: Mapped[str] = mapped_column(String(20), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending", index=True)
    # The provider's id for this payment (MTN's X-Reference-Id), and why it failed if it did.
    provider_reference: Mapped[str | None] = mapped_column(String(80), unique=True)
    failure_reason: Mapped[str | None] = mapped_column(String(300))
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    refunded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    refund_reference: Mapped[str | None] = mapped_column(String(160))

    request: Mapped[RepairRequest] = relationship(lazy="joined")

    __table_args__ = (CheckConstraint("amount_cents > 0", name="ck_payment_positive"),)

    @property
    def code(self) -> str:
        return f"PAY-{self.number}"


# ----------------------------------------------------------- posted problems and offers


class JobPost(TimestampMixin, Base):
    """A problem a customer describes once; nearby verified technicians answer with offers."""

    __tablename__ = "job_posts"
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    number: Mapped[int] = mapped_column(Integer, unique=True, nullable=False)
    customer_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    category_slug: Mapped[str] = mapped_column(String(100), nullable=False)
    device: Mapped[str] = mapped_column(String(160), nullable=False)
    issue: Mapped[str] = mapped_column(Text, nullable=False)
    service_mode: Mapped[ServiceMode] = mapped_column(enum_type(ServiceMode, "post_service_mode"), nullable=False)
    # Technicians see the area and their distance, never the exact position or the contact details.
    area: Mapped[str] = mapped_column(String(160), nullable=False)
    latitude: Mapped[float | None] = mapped_column(Float)
    longitude: Mapped[float | None] = mapped_column(Float)
    preferred_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    contact_name: Mapped[str] = mapped_column(String(160), nullable=False)
    contact: Mapped[str] = mapped_column(String(320), nullable=False)
    photos: Mapped[list] = mapped_column(JSON, nullable=False, default=list, server_default="[]")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="open")
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    device_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("devices.id", ondelete="SET NULL"))
    organization_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("organizations.id", ondelete="SET NULL"))

    customer: Mapped[User] = relationship(lazy="joined")
    offers: Mapped[list[JobOffer]] = relationship(
        order_by="JobOffer.created_at", back_populates="post", cascade="all, delete-orphan", lazy="selectin"
    )

    __table_args__ = (Index("ix_job_posts_status_expires", "status", "expires_at"),)

    @property
    def code(self) -> str:
        return f"JOB-{self.number}"


class JobOffer(TimestampMixin, Base):
    __tablename__ = "job_offers"
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    post_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("job_posts.id", ondelete="CASCADE"), nullable=False)
    technician_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("technician_profiles.id", ondelete="CASCADE"), nullable=False, index=True
    )
    amount_cents: Mapped[int] = mapped_column(Integer, nullable=False)
    items: Mapped[list] = mapped_column(JSON, nullable=False, default=list, server_default="[]")
    message: Mapped[str] = mapped_column(String(1000), nullable=False, default="")
    ready_in: Mapped[str] = mapped_column(String(80), nullable=False, default="")
    warranty_days: Mapped[int] = mapped_column(Integer, nullable=False, default=30)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")

    post: Mapped[JobPost] = relationship(back_populates="offers")
    technician: Mapped[TechnicianProfile] = relationship(lazy="joined")

    __table_args__ = (
        UniqueConstraint("post_id", "technician_id", name="uq_job_offer_technician"),
        CheckConstraint("amount_cents > 0", name="ck_job_offer_positive"),
    )


# ------------------------------------------------------------------------- proof of work


class WorkSample(TimestampMixin, Base):
    """Before and after photos of a finished repair, public once the customer agrees."""

    __tablename__ = "work_samples"
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    request_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("repair_requests.id", ondelete="CASCADE"), unique=True, nullable=False)
    technician_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("technician_profiles.id", ondelete="CASCADE"), nullable=False, index=True
    )
    before_url: Mapped[str] = mapped_column(Text, nullable=False)
    after_url: Mapped[str] = mapped_column(Text, nullable=False)
    caption: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")

    request: Mapped[RepairRequest] = relationship(lazy="joined")


# ---------------------------------------------------------------- devices and businesses


class Organization(TimestampMixin, Base):
    """A school, office or hotel whose staff share devices and one monthly statement."""

    __tablename__ = "organizations"
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    number: Mapped[int] = mapped_column(Integer, unique=True, nullable=False)
    name: Mapped[str] = mapped_column(String(160), nullable=False)
    tin: Mapped[str | None] = mapped_column(String(20))
    address: Mapped[str] = mapped_column(String(240), nullable=False, default="")

    members: Mapped[list[OrganizationMember]] = relationship(
        order_by="OrganizationMember.created_at", cascade="all, delete-orphan", lazy="selectin"
    )


class OrganizationMember(Base):
    """A person belongs to at most one business. The owner sees every repair; staff see their own."""

    __tablename__ = "organization_members"
    user_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    organization_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True)
    role: Mapped[str] = mapped_column(String(12), nullable=False, default="staff")  # "owner" or "staff"
    created_at: Mapped[datetime] = created_col()

    user: Mapped[User] = relationship(lazy="joined")


class OrganizationInvite(Base):
    """Waits for the person who owns this (confirmed) email address to accept it."""

    __tablename__ = "organization_invites"
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    organization_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False)
    email: Mapped[str] = mapped_column(String(320), nullable=False, index=True)
    created_at: Mapped[datetime] = created_col()

    organization: Mapped[Organization] = relationship(lazy="joined")

    __table_args__ = (UniqueConstraint("organization_id", "email", name="uq_organization_invite_email"),)


class Device(TimestampMixin, Base):
    """A device the customer (or their business) saved, to keep its repairs, receipts and warranties together."""

    __tablename__ = "devices"
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    owner_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    organization_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("organizations.id", ondelete="SET NULL"), index=True)
    name: Mapped[str] = mapped_column(String(160), nullable=False)
    category_slug: Mapped[str | None] = mapped_column(String(100))
    # Serial number or IMEI: only shown to the owner (and their business).
    serial: Mapped[str] = mapped_column(String(80), nullable=False, default="")
    notes: Mapped[str] = mapped_column(String(500), nullable=False, default="")


# ---------------------------------------------------------------------------- referrals


class ReferralReward(TimestampMixin, Base):
    """Owed to someone whose guest finished a first repair. An administrator checks and sends it."""

    __tablename__ = "referral_rewards"
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    referrer_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    # Unique: one reward per invited person, however many repairs follow.
    referred_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("users.id", ondelete="CASCADE"), unique=True, nullable=False)
    request_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("repair_requests.id", ondelete="SET NULL"))
    amount_cents: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending", index=True)  # pending, sent, rejected
    reference: Mapped[str | None] = mapped_column(String(160))
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    referrer: Mapped[User] = relationship(foreign_keys=[referrer_id], lazy="joined")
    referred: Mapped[User] = relationship(foreign_keys=[referred_id], lazy="joined")


# ----------------------------------------------------------------------- activity


class ActivityEvent(Base):
    """Platform-wide audit/activity feed surfaced on the administrator dashboard."""

    __tablename__ = "activity_events"
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=new_id)
    actor_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("users.id", ondelete="SET NULL"))
    action: Mapped[str] = mapped_column(String(80), nullable=False)
    title: Mapped[str] = mapped_column(String(180), nullable=False)
    detail: Mapped[str] = mapped_column(String(1000), nullable=False)
    tone: Mapped[ActivityTone] = mapped_column(enum_type(ActivityTone, "activity_tone"), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False, index=True)
