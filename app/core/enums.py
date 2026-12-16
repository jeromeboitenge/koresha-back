from enum import StrEnum


class UserRole(StrEnum):
    CUSTOMER = "customer"
    TECHNICIAN = "technician"
    ADMIN = "admin"


class AccountStatus(StrEnum):
    ACTIVE = "active"
    SUSPENDED = "suspended"


class VerificationStatus(StrEnum):
    UNVERIFIED = "unverified"
    PENDING = "pending"
    VERIFIED = "verified"
    REJECTED = "rejected"


class RequestStatus(StrEnum):
    PENDING = "pending"
    ACCEPTED = "accepted"
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    DECLINED = "declined"


class ServiceMode(StrEnum):
    IN_SHOP = "In-shop"
    ON_SITE = "On-site"
    PICKUP = "Pickup & drop-off"


class AppointmentStatus(StrEnum):
    SCHEDULED = "scheduled"
    COMPLETED = "completed"
    CANCELLED = "cancelled"


class QuoteStatus(StrEnum):
    """A technician's price proposal, stored as text on the request."""

    PENDING = "pending"  # waiting for the customer
    ACCEPTED = "accepted"
    DECLINED = "declined"
    EXPIRED = "expired"  # the job finished or was cancelled before the customer answered


class ReviewStatus(StrEnum):
    VISIBLE = "visible"
    FLAGGED = "flagged"
    HIDDEN = "hidden"


class ReportStatus(StrEnum):
    OPEN = "open"
    RESOLVED = "resolved"
    DISMISSED = "dismissed"


class PayoutStatus(StrEnum):
    PENDING = "pending"
    PAID = "paid"
    REJECTED = "rejected"  # an administrator declined it; the amount returns to the balance


class NotificationKind(StrEnum):
    REQUEST = "request"
    APPOINTMENT = "appointment"
    MESSAGE = "message"
    REVIEW = "review"
    VERIFICATION = "verification"
    PAYOUT = "payout"
    SYSTEM = "system"


class ActivityTone(StrEnum):
    BRAND = "brand"
    GREEN = "green"
    AMBER = "amber"
    RED = "red"
