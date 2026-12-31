"""Request/response contracts. JSON is camelCase on the wire; Python stays snake_case."""

from __future__ import annotations

import re
from datetime import date as Date
from datetime import datetime
from typing import Annotated, Generic, Literal, TypeVar

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints, model_validator
from pydantic.alias_generators import to_camel

from app.core.enums import (
    AccountStatus,
    AppointmentStatus,
    DisputeOutcome,
    DisputeReason,
    DisputeStatus,
    NotificationKind,
    PaymentStatus,
    PayoutStatus,
    QuoteStatus,
    RequestStatus,
    ReviewStatus,
    ServiceMode,
    UserRole,
    VerificationStatus,
)

EMAIL_RE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")


def _email(value: str) -> str:
    value = value.strip().lower()
    if not EMAIL_RE.match(value) or len(value) > 320:
        raise ValueError("Enter a valid email address")
    return value


Email = Annotated[str, AfterValidator(_email)]
Text80 = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
Text160 = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)]
Password = Annotated[str, StringConstraints(min_length=8, max_length=128)]
T = TypeVar("T")


class Schema(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, from_attributes=True)


class Page(Schema, Generic[T]):
    items: list[T]
    total: int
    limit: int
    offset: int


class Ok(Schema):
    message: str


# --------------------------------------------------------------------------- auth


class UserOut(Schema):
    id: str
    email: str
    name: str
    first_name: str
    last_name: str
    initials: str
    phone: str | None
    city: str | None
    role: UserRole
    status: AccountStatus
    avatar_url: str | None
    email_verified: bool = False
    technician_slug: str | None = None
    verification_status: VerificationStatus | None = None
    preferences: dict
    two_factor_enabled: bool = False
    created_at: datetime


class RegisterIn(Schema):
    full_name: Text160
    email: Email
    password: Password
    role: Literal["customer", "technician"] = "customer"
    phone: str | None = Field(default=None, max_length=32)
    city: str | None = Field(default=None, max_length=100)
    specialties: list[str] = Field(default_factory=list, max_length=12)
    experience_years: int | None = Field(default=None, ge=0, le=60)
    bio: str | None = Field(default=None, max_length=2000)
    referral_code: str | None = Field(default=None, max_length=32)


class PushTokenIn(Schema):
    token: str = Field(min_length=10, max_length=255, pattern=r"^Expo(nent)?PushToken\[.+\]$")
    platform: Literal["ios", "android"]


class DeleteAccountIn(Schema):
    password: str = Field(min_length=1, max_length=128)


class LoginIn(Schema):
    email: Email
    password: str = Field(min_length=1, max_length=128)
    remember_me: bool = True
    # Two-factor sign-in: from the authenticator app, or a recovery code.
    code: str | None = Field(default=None, max_length=32)


class AuthOut(Schema):
    user: UserOut
    access_token: str
    token_type: str = "Bearer"
    expires_in: int
    # Mobile app only (X-Koresha-Client: mobile): browsers get it as an httpOnly cookie instead.
    refresh_token: str | None = None
    # Development only (ALLOW_DEV_TOKENS): the email code, since no mail may be configured locally.
    dev_code: str | None = None


class EmailCodeOut(Schema):
    message: str
    dev_code: str | None = None


class VerifyEmailIn(Schema):
    code: str = Field(pattern=r"^\s*\d{6}\s*$")


class PhotoIn(Schema):
    # data:image/jpeg;base64,... — the browser resizes before upload, so this stays small.
    image: str = Field(min_length=32, max_length=3_000_000)


class RequestPhotoIn(PhotoIn):
    stage: Literal["", "received", "returned"] = ""


class LocationIn(Schema):
    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)
    accuracy: float | None = Field(default=None, ge=0, le=100_000)


class ForgotPasswordIn(Schema):
    email: Email


class ForgotPasswordOut(Schema):
    message: str
    # Development only (ALLOW_DEV_TOKENS): the emailed code.
    dev_code: str | None = None


class ResetPasswordIn(Schema):
    email: Email
    code: str = Field(pattern=r"^\s*\d{6}\s*$")
    new_password: Password


class ChangePasswordIn(Schema):
    current_password: str = Field(min_length=1, max_length=128)
    new_password: Password


class TwoFactorSetupIn(Schema):
    password: str = Field(min_length=1, max_length=128)


class TwoFactorSetupOut(Schema):
    key: str  # to type in when the QR code can't be scanned
    qr_code: str  # an SVG image as a data: address


class TwoFactorCodeIn(Schema):
    code: str = Field(min_length=6, max_length=32)


class TwoFactorOffIn(TwoFactorCodeIn):
    password: str = Field(min_length=1, max_length=128)


class RecoveryCodesOut(Schema):
    recovery_codes: list[str]  # shown once


class SessionOut(Schema):
    id: str
    device: str
    ip_address: str | None
    created_at: datetime
    last_used_at: datetime
    current: bool


class ProfileUpdateIn(Schema):
    full_name: Text160 | None = None
    email: Email | None = None
    # Required to change the email: whoever controls it can reset the password.
    current_password: str | None = Field(default=None, max_length=128)
    phone: str | None = Field(default=None, max_length=32)
    city: str | None = Field(default=None, max_length=100)
    bio: str | None = Field(default=None, max_length=5000)
    preferences: dict[str, bool] | None = None


# ---------------------------------------------------------------------- catalogue


class RepairPrice(Schema):
    name: str
    price: str
    duration: str


class CategoryOut(Schema):
    id: str
    name: str
    short_name: str
    description: str
    starting_price: float
    turnaround: str
    common_fixes: list[str]
    technician_count: int
    repairs: list[RepairPrice]
    popular_devices: list[str]
    average_rating: float


class ServiceItemOut(Schema):
    id: str
    name: str
    price: float
    price_label: str
    duration: str
    category: str | None


class ReviewOut(Schema):
    id: str
    photos: list[str] = []
    author: str
    author_initials: str
    rating: int
    created_at: datetime
    device: str
    comment: str
    reply: str | None
    request_id: str | None
    technician_id: str
    technician_name: str
    status: ReviewStatus
    edited_at: datetime | None = None


class CommentIn(Schema):
    body: Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=1000)]


class CommentOut(Schema):
    id: str
    author: str
    author_initials: str
    repaired: bool  # the author had a repair completed by this technician
    body: str
    reply: str | None
    created_at: datetime
    technician_id: str
    technician_name: str
    status: ReviewStatus
    held: bool


class TechnicianCardOut(Schema):
    id: str
    name: str
    avatar: str | None
    title: str
    location: str
    verified: bool
    rating: float
    review_count: int
    experience_years: int
    completed_jobs: int
    response_time: str
    categories: list[str]
    specialization: str
    skills: list[str]
    services: list[ServiceItemOut]
    starting_price: float
    available_today: bool
    next_available: str
    service_modes: list[ServiceMode]
    # Straight-line distance from the visitor, when they shared their location.
    distance_km: float | None = None
    # An example profile (see app.services.samples): labelled on the site.
    sample: bool = False
    # False for samples on the live site: they can't be booked or messaged.
    bookable: bool = True
    # Measured from real replies (app.services.stats); null until there is enough activity.
    response_minutes: int | None = None
    response_rate: float | None = None
    # Earned automatically: "top_rated", "fast_responder", "repairs_100".
    badges: list[str] = []
    # How far the technician travels for on-site visits and pickups.
    service_radius_km: int | None = None
    # Used for ranking only; not published.
    reliability: float | None = Field(default=None, exclude=True)


class WorkingHoursIn(Schema):
    # Weekday ("mon"…"sun") → ["08:00", "18:00"], or null when closed.
    hours: dict[str, list[str] | None]


class SlotOut(Schema):
    starts_at: datetime
    time: str
    available: bool


class AvailabilityDayOut(Schema):
    date: Date
    open: bool
    slots: list[SlotOut]


class TrustFact(Schema):
    key: Literal["identity", "repairs", "reviews", "reliability", "answers"]
    ok: bool | None  # null: not enough activity to say
    value: str


class TrustOut(Schema):
    level: Literal["unverified", "verified", "trusted", "highly_trusted"]
    facts: list[TrustFact]


class TechnicianDetailOut(TechnicianCardOut):
    trust: TrustOut | None = None
    working_hours: dict[str, list[str] | None] = {}
    latitude: float | None = None
    longitude: float | None = None
    bio: str
    languages: list[str]
    certifications: list[str]
    rating_breakdown: list[int]
    member_since: datetime
    warranty_days: int
    reviews: list[ReviewOut]
    # What Koresha checked ("Identity match", ...), when, and until when it counts.
    verified_checks: list[str] = []
    verified_at: datetime | None = None
    work_samples: list[WorkSampleOut] = []


class PlatformStatsOut(Schema):
    devices_repaired: int
    average_rating: float
    verified_technicians: int
    median_response: str
    locations: list[str]


# ----------------------------------------------------------------------- requests


class RequestCreateIn(Schema):
    technician_id: str = Field(min_length=1, max_length=180, description="Technician slug")
    service_id: str | None = None
    service_name: Text160
    device: Text160
    issue: str = Field(min_length=10, max_length=5000)
    service_mode: ServiceMode
    preferred_at: datetime | None = None
    contact_name: Text160
    contact: str = Field(min_length=5, max_length=320)
    location: str | None = Field(default=None, max_length=160)
    device_id: str | None = Field(default=None, max_length=36)
    for_business: bool = False


class RequestGroupIn(Schema):
    """One repair sent to up to three technicians, to compare their quotes and pick one."""

    technician_ids: list[str] = Field(min_length=1, max_length=3, description="Technician slugs")
    category: str = Field(min_length=1, max_length=100)
    device: Text160
    issue: str = Field(min_length=10, max_length=5000)
    service_mode: ServiceMode
    preferred_at: datetime | None = None
    contact_name: Text160
    contact: str = Field(min_length=5, max_length=320)
    location: str | None = Field(default=None, max_length=160)
    device_id: str | None = Field(default=None, max_length=36)
    for_business: bool = False


class RequestUpdateOut(Schema):
    id: str
    text: str
    created_at: datetime


class DisputeIn(Schema):
    reason: DisputeReason
    description: str = Field(min_length=10, max_length=2000)


class DisputeResponseIn(Schema):
    text: str = Field(min_length=5, max_length=2000)


class DisputeResolveIn(Schema):
    outcome: DisputeOutcome
    note: str = Field(min_length=5, max_length=2000)


class DisputeOut(Schema):
    id: str
    code: str
    request_id: str
    request_code: str
    device: str
    service: str
    amount: float
    customer_name: str
    technician_name: str
    reason: DisputeReason
    description: str
    status: DisputeStatus
    outcome: DisputeOutcome | None = None
    technician_response: str
    technician_responded_at: datetime | None = None
    resolution_note: str
    resolved_at: datetime | None = None
    accepted_by_technician: bool = False
    redone_at: datetime | None = None
    # When the technician must have answered, or finished the free repair.
    due_at: datetime | None = None
    created_at: datetime


class TechnicianReportRow(Schema):
    slug: str
    name: str
    requests: int
    completed: int
    gross: float
    rating: float
    average_accept_hours: float | None
    disputes: int


class ReportOut(Schema):
    days: int
    requests: int
    completed: int
    completion_rate: float
    cancellation_rate: float
    gross_volume: float
    platform_fees: float
    average_job_value: float
    average_accept_hours: float | None
    disputes: int
    dispute_rate: float
    payments_collected: float
    technicians: list[TechnicianReportRow]


class PaymentsConfigOut(Schema):
    enabled: bool
    provider: str
    label: str


class PaymentIn(Schema):
    phone: str = Field(min_length=9, max_length=20)


class PaymentRefundIn(Schema):
    reference: str = Field(min_length=3, max_length=160)


class PaymentOut(Schema):
    id: str
    code: str
    request_id: str
    request_code: str
    device: str
    customer_name: str
    technician_name: str
    amount: float
    currency: str
    provider: str
    phone: str  # masked, e.g. 2507•••••567
    status: PaymentStatus
    failure_reason: str | None = None
    paid_at: datetime | None = None
    refunded_at: datetime | None = None
    refund_reference: str | None = None
    created_at: datetime


class RequestPhotoOut(Schema):
    id: str
    url: str
    stage: str = ""
    by_technician: bool
    created_at: datetime


class PriceItemIn(Schema):
    kind: Literal["labour", "part", "other"]
    label: Text80
    amount: float = Field(ge=0, le=100_000_000)
    part_type: Literal["original", "compatible", "used"] | None = None

    @model_validator(mode="after")
    def parts_say_what_they_are(self):
        if self.kind == "part" and self.part_type is None:
            raise ValueError("Say whether each part is original, compatible or used")
        return self


class PriceItemOut(Schema):
    kind: str
    label: str
    amount: float
    part_type: str | None = None


class HandoverOut(Schema):
    received_at: datetime | None = None
    returned_at: datetime | None = None
    # What the next code confirms: "received" (by the technician), "returned" (to the customer) or nothing.
    next: str | None = None
    code: str | None = None  # only ever sent to the customer
    locked: bool = False


class HandoverIn(Schema):
    code: str = Field(pattern=r"^\d{6}$")


class WorkSampleIn(Schema):
    before_photo_id: str = Field(max_length=36)
    after_photo_id: str = Field(max_length=36)
    caption: str = Field(default="", max_length=200)


class WorkSampleAnswerIn(Schema):
    agree: bool


class WorkSampleOut(Schema):
    id: str
    before_url: str
    after_url: str
    caption: str
    device: str
    service: str
    status: str
    created_at: datetime


class QuoteOut(Schema):
    amount: float
    items: list[PriceItemOut] = []
    note: str
    status: QuoteStatus
    sent_at: datetime
    responded_at: datetime | None = None


class QuoteIn(Schema):
    # Either a single amount, or lines that add up to it.
    amount: float | None = Field(default=None, gt=0, le=100_000_000)
    items: list[PriceItemIn] = Field(default_factory=list, max_length=20)
    note: str = Field(default="", max_length=500)


class QuoteResponseIn(Schema):
    accept: bool


class ReceiptOut(Schema):
    number: str
    request_code: str
    issued_at: datetime
    currency: str
    amount: float
    service: str
    device: str
    mode: ServiceMode
    location: str
    customer_name: str
    customer_email: str
    technician_name: str
    business_name: str | None
    technician_city: str | None
    accepted_at: datetime | None
    completed_at: datetime
    confirmed_at: datetime | None
    warranty_days: int
    warranty_until: datetime | None
    items: list[PriceItemOut] = []
    business_name_billed: str | None = None


class RequestOut(Schema):
    id: str
    code: str
    customer_id: str
    customer_name: str
    customer_initials: str
    technician_id: str
    technician_name: str
    technician_avatar: str | None
    device: str
    service: str
    category: str
    location: str
    mode: ServiceMode
    issue: str
    estimate: float
    status: RequestStatus
    step: int
    preferred_at: datetime | None
    contact_name: str | None = None
    contact: str | None = None
    created_at: datetime
    updated_at: datetime
    completed_at: datetime | None = None
    confirmed_at: datetime | None = None
    has_review: bool
    conversation_id: str | None
    updates: list[RequestUpdateOut]
    quote: QuoteOut | None = None
    warranty_until: datetime | None = None
    photos: list[RequestPhotoOut] = []
    # The latest dispute on this repair, and whether the customer may open one now.
    dispute: DisputeOut | None = None
    can_dispute: bool = False
    # The latest Mobile Money payment for this repair, if any.
    payment: PaymentOut | None = None
    # Sent to several technicians at once to compare quotes: how many, and whether the customer
    # still has to pick one (more than one of them is still open).
    group_id: str | None = None
    group_size: int = 1
    group_open: bool = False
    price_items: list[PriceItemOut] = []
    handover: HandoverOut = HandoverOut()
    work_sample: WorkSampleOut | None = None
    device_id: str | None = None
    for_business: bool = False


class RequestStatusIn(Schema):
    status: RequestStatus
    note: str | None = Field(default=None, max_length=1000)
    estimate: float | None = Field(default=None, ge=0, le=100_000_000)


class RequestProgressIn(Schema):
    text: str = Field(min_length=3, max_length=1000)
    step: int | None = Field(default=None, ge=0, le=5)


class ReviewCreateIn(Schema):
    rating: int = Field(ge=1, le=5)
    comment: str = Field(min_length=10, max_length=3000)


# ------------------------------------------------------------------- appointments


class AppointmentOut(Schema):
    id: str
    request_id: str
    request_code: str
    title: str
    with_name: str
    with_avatar: str | None
    with_initials: str
    starts_at: datetime
    duration_minutes: int
    location: str
    mode: ServiceMode
    status: AppointmentStatus


MAX_APPOINTMENT_MINUTES = 720


class AppointmentCreateIn(Schema):
    title: Text160
    starts_at: datetime
    duration_minutes: int = Field(default=60, ge=10, le=MAX_APPOINTMENT_MINUTES)
    location: str = Field(default="", max_length=240)
    mode: ServiceMode | None = None


class AppointmentUpdateIn(Schema):
    starts_at: datetime | None = None
    duration_minutes: int | None = Field(default=None, ge=10, le=MAX_APPOINTMENT_MINUTES)
    status: AppointmentStatus | None = None


# ---------------------------------------------------------------------- messaging


class MessageOut(Schema):
    id: str
    sender_id: str
    mine: bool
    body: str
    created_at: datetime
    read_at: datetime | None = None  # when the other person saw it
    warning: str | None = None  # looks like a scam: shown to the person receiving it


class PresenceOut(Schema):
    other_typing: bool


class ConversationOut(Schema):
    id: str
    name: str
    avatar: str | None
    initials: str
    subtitle: str
    online: bool
    unread: int
    last_message_at: datetime
    request_id: str | None
    request_code: str | None
    last_message: str | None


class ConversationStartIn(Schema):
    technician_id: str | None = Field(default=None, description="Technician slug (customers)")
    request_id: str | None = None


class MessageCreateIn(Schema):
    body: str = Field(min_length=1, max_length=5000)


# ------------------------------------------------------------------ notifications


class NotificationOut(Schema):
    id: str
    kind: NotificationKind
    title: str
    detail: str
    link: str | None
    unread: bool
    created_at: datetime


# ---------------------------------------------------------------- technician self


class ServiceIn(Schema):
    name: Text160
    price: float = Field(ge=0, le=100_000_000)
    duration: str = Field(min_length=1, max_length=60)
    category: str | None = Field(default=None, max_length=100)


class TechnicianSelfUpdateIn(Schema):
    title: str | None = Field(default=None, min_length=2, max_length=160)
    business_name: str | None = Field(default=None, max_length=160)
    specialization: str | None = Field(default=None, max_length=200)
    bio: str | None = Field(default=None, max_length=5000)
    years_experience: int | None = Field(default=None, ge=0, le=60)
    categories: list[str] | None = Field(default=None, max_length=12)
    skills: list[str] | None = Field(default=None, max_length=30)
    languages: list[str] | None = Field(default=None, max_length=15)
    service_modes: list[ServiceMode] | None = Field(default=None, max_length=3)
    available_today: bool | None = None
    instant_booking: bool | None = None
    next_available: str | None = Field(default=None, max_length=80)
    warranty_days: int | None = Field(default=None, ge=0, le=730)
    service_radius_km: int | None = Field(default=None, ge=1, le=300)

    @model_validator(mode="after")
    def no_null_required_fields(self):
        """Omit a field to keep it; business_name and service_radius_km can be cleared with null."""
        optional = ("business_name", "service_radius_km")
        cleared = [name for name in self.model_fields_set if name not in optional and getattr(self, name) is None]
        if cleared:
            raise ValueError(f"{', '.join(sorted(cleared))} cannot be empty")
        return self


class TechnicianSelfOut(TechnicianDetailOut):
    profile_id: str
    business_name: str | None
    instant_booking: bool
    verification_status: VerificationStatus
    verification_note: str | None
    payout_method: str | None
    email_verified: bool
    has_photo: bool
    has_location: bool
    onboarding_complete: bool
    location_accuracy_m: float | None = None
    verification_expires_at: datetime | None = None
    renewal_requested_at: datetime | None = None
    can_renew: bool = False


class EarningsPoint(Schema):
    label: str
    earnings: float
    jobs: int


class PayoutOut(Schema):
    id: str
    code: str
    created_at: datetime
    jobs: int
    amount: float
    method: str
    status: PayoutStatus
    processed_at: datetime | None = None
    reference: str | None = None


class PayoutMethodIn(Schema):
    label: str = Field(min_length=4, max_length=120, description='e.g. "MTN MoMo · 0788 123 456"')


class AdminPayoutOut(PayoutOut):
    technician_name: str
    technician_slug: str
    technician_email: str


class PayoutDecisionIn(Schema):
    action: Literal["paid", "reject"]
    reference: str | None = Field(default=None, max_length=160)


class DemoDataCount(Schema):
    label: str
    count: int


class DemoDataOut(Schema):
    """What the sample (@demo.koresha) data consists of; `accounts` is 0 when there is none."""

    accounts: int
    items: list[DemoDataCount]
    real_technicians_affected: int


class DemoDataDeleteIn(Schema):
    confirm: Literal["DELETE"]


class EarningsOut(Schema):
    available_balance: float
    awaiting_confirmation: float = 0
    auto_confirm_days: int = 3
    pending_payouts: float
    lifetime_earnings: float
    this_month: float
    last_month: float
    jobs_this_month: int
    average_job_value: float
    platform_fee_percent: int
    # False: only repairs paid through Koresha reach the balance.
    cash_jobs_withdrawable: bool = False
    # Withdrawals are paused until then because the payout account just changed.
    withdrawals_paused_until: datetime | None = None
    monthly: list[EarningsPoint]
    weekly: list[EarningsPoint]
    payouts: list[PayoutOut]


class WithdrawIn(Schema):
    amount: float = Field(ge=1000, le=100_000_000)  # RWF


class ReplyIn(Schema):
    reply: str = Field(min_length=3, max_length=2000)


class FlagIn(Schema):
    reason: str = Field(min_length=3, max_length=300)


class ReportIn(Schema):
    target: str = Field(min_length=2, max_length=200)
    reason: str = Field(min_length=3, max_length=200)
    details: str = Field(min_length=10, max_length=5000)
    request_id: str | None = None


# -------------------------------------------------------------------------- admin


class SeriesPoint(Schema):
    label: str
    value: float
    secondary: float = 0


class CategoryShare(Schema):
    category: str
    label: str
    requests: int


class AdminStatsOut(Schema):
    total_customers: int
    customers_this_month: int
    active_technicians: int
    technician_cities: int
    total_requests: int
    requests_this_month: int
    completed_requests: int
    completion_rate: float
    pending_verifications: int
    verified_technicians: int
    verified_share: float
    open_moderation: int
    open_disputes: int = 0
    pending_payouts: int = 0
    gross_volume: float
    weekly_volume: list[SeriesPoint]
    weekly_change: float
    monthly_growth: list[SeriesPoint]
    category_distribution: list[CategoryShare]


class AdminUserOut(Schema):
    id: str
    name: str
    initials: str
    email: str
    role: UserRole
    location: str
    joined: datetime
    verification: VerificationStatus
    status: AccountStatus
    requests: int
    technician_slug: str | None


class AdminCreateUserIn(Schema):
    """An administrator adds someone. Technicians also need a city, phone and at least one specialty."""

    full_name: Text160
    email: Email
    role: UserRole
    phone: str | None = Field(default=None, max_length=32)
    city: str | None = Field(default=None, max_length=100)
    specialties: list[str] = Field(default_factory=list, max_length=12)
    experience_years: int | None = Field(default=None, ge=0, le=60)


class TemporaryPasswordOut(Schema):
    """Shown to the administrator once, to pass on; the person changes it after signing in."""

    user: AdminUserOut
    temporary_password: str


class SupportViewOut(Schema):
    """A short, read-only access token for seeing the app exactly as this user sees it."""

    user: UserOut
    access_token: str
    expires_in: int


class AccountStatusIn(Schema):
    status: AccountStatus
    reason: str = Field(min_length=3, max_length=1000)


class VerificationOut(Schema):
    id: str
    user_id: str
    technician_slug: str
    name: str
    initials: str
    email: str
    avatar: str | None
    location: str
    specialty: str
    experience_years: int
    submitted_at: datetime | None
    documents: list[dict]
    note: str | None
    checks: list[dict]
    status: VerificationStatus
    phone: str | None = None
    email_verified: bool = False
    has_photo: bool = False
    latitude: float | None = None
    longitude: float | None = None
    location_accuracy_m: float | None = None
    onboarding_complete: bool = False
    expires_at: datetime | None = None
    renewal_requested_at: datetime | None = None


class VerificationDecisionIn(Schema):
    status: Literal["verified", "rejected", "pending"]
    # Labels of the checks that were really done. Left out = all of them (older clients).
    checks: list[str] | None = Field(default=None, max_length=10)
    note: str | None = Field(default=None, max_length=1000)


class AdminRequestOut(Schema):
    id: str
    code: str
    customer: str
    technician: str
    device: str
    category: str
    city: str
    created_at: datetime
    amount: float
    status: RequestStatus


class ModerationItemOut(Schema):
    id: str
    kind: Literal["review", "comment", "report"]
    author: str
    target: str
    rating: int | None
    reason: str
    excerpt: str
    created_at: datetime


class ModerationActionIn(Schema):
    action: Literal["approve", "hide", "resolve", "dismiss"]
    note: str | None = Field(default=None, max_length=2000)


class ActivityOut(Schema):
    id: str
    action: str
    title: str
    detail: str
    tone: str
    created_at: datetime


# --------------------------------------------------------- posted problems and offers


class JobPostIn(Schema):
    category: str = Field(min_length=1, max_length=100)
    device: Text160
    issue: str = Field(min_length=10, max_length=5000)
    service_mode: ServiceMode
    area: Text160
    latitude: float | None = Field(default=None, ge=-90, le=90)
    longitude: float | None = Field(default=None, ge=-180, le=180)
    preferred_at: datetime | None = None
    contact_name: Text160
    contact: str = Field(min_length=5, max_length=320)
    device_id: str | None = Field(default=None, max_length=36)
    for_business: bool = False


class JobOfferIn(QuoteIn):
    message: str = Field(default="", max_length=1000)
    ready_in: str = Field(default="", max_length=80)
    warranty_days: int = Field(ge=0, le=730)


class JobOfferOut(Schema):
    id: str
    technician_id: str
    technician_name: str
    technician_avatar: str | None
    rating: float
    review_count: int
    completed_jobs: int
    trust_level: str
    distance_km: float | None = None
    amount: float
    items: list[PriceItemOut] = []
    message: str
    ready_in: str
    warranty_days: int
    status: str
    created_at: datetime


class JobPostPhotoOut(Schema):
    id: str
    url: str


class JobPostOut(Schema):
    id: str
    code: str
    category: str
    device: str
    issue: str
    service_mode: ServiceMode
    area: str
    preferred_at: datetime | None
    photos: list[JobPostPhotoOut] = []
    status: str
    expires_at: datetime
    created_at: datetime
    customer_name: str  # first name only for technicians
    offer_count: int
    # The customer sees every offer; a technician sees only their own.
    offers: list[JobOfferOut] = []
    distance_km: float | None = None
    request_id: str | None = None  # the repair that came out of it


# ---------------------------------------------------------------- devices and businesses


class DeviceIn(Schema):
    name: Text160
    category: str | None = Field(default=None, max_length=100)
    serial: str = Field(default="", max_length=80)
    notes: str = Field(default="", max_length=500)
    for_business: bool = False
    # Save the device of a past repair, which becomes its first history entry.
    request_id: str | None = Field(default=None, max_length=36)


class DeviceUpdateIn(Schema):
    name: Text160 | None = None
    category: str | None = Field(default=None, max_length=100)
    serial: str | None = Field(default=None, max_length=80)
    notes: str | None = Field(default=None, max_length=500)


class DeviceOut(Schema):
    id: str
    name: str
    category: str | None
    serial: str
    notes: str
    for_business: bool
    mine: bool
    repairs: int
    spent: float
    last_repair_at: datetime | None = None
    warranty_until: datetime | None = None
    created_at: datetime


class DeviceRepairOut(Schema):
    request_id: str
    code: str
    service: str
    technician_name: str
    technician_id: str
    status: RequestStatus
    amount: float
    created_at: datetime
    completed_at: datetime | None
    warranty_until: datetime | None
    mine: bool  # only the person who asked for the repair can open it from their dashboard


class DeviceDetailOut(DeviceOut):
    history: list[DeviceRepairOut]


class BusinessIn(Schema):
    name: Text160
    tin: str | None = Field(default=None, pattern=r"^\d{9}$", description="Rwandan TIN: 9 digits")
    address: str = Field(default="", max_length=240)


class BusinessInviteIn(Schema):
    email: Email


class BusinessMemberOut(Schema):
    user_id: str
    name: str
    email: str
    role: str
    joined_at: datetime


class BusinessInviteOut(Schema):
    id: str
    business_name: str
    email: str
    created_at: datetime


class BusinessOut(Schema):
    id: str
    name: str
    tin: str | None
    address: str
    role: str
    members: list[BusinessMemberOut] = []
    invites: list[BusinessInviteOut] = []


class BusinessPageOut(Schema):
    business: BusinessOut | None = None
    # Invitations sent to me, waiting for my answer.
    received: list[BusinessInviteOut] = []


class StatementLine(Schema):
    request_id: str
    code: str
    receipt_number: str
    completed_at: datetime
    device: str
    service: str
    technician_name: str
    requested_by: str
    amount: float
    paid_online: bool


class BusinessStatementOut(Schema):
    number: str
    month: str
    business_name: str
    tin: str | None
    address: str
    currency: str
    lines: list[StatementLine]
    total: float
    open_repairs: int


# ---------------------------------------------------------------------------- referrals


class ReferralGuestOut(Schema):
    name: str  # first name only
    joined_at: datetime
    status: str  # joined, checking, rewarded, not_rewarded


class ReferralsOut(Schema):
    code: str
    reward: float  # 0 = invitations earn nothing at the moment
    earned: float
    guests: list[ReferralGuestOut]


class ReferralRewardOut(Schema):
    id: str
    referrer_name: str
    referrer_email: str
    referrer_phone: str | None
    guest_name: str
    guest_role: UserRole
    request_code: str | None
    amount: float
    status: str
    reference: str | None
    created_at: datetime
    processed_at: datetime | None


class ReferralDecisionIn(Schema):
    status: Literal["sent", "rejected"]
    reference: str = Field(default="", max_length=160)
