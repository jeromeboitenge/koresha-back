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


class DisputeReason(StrEnum):
    NOT_FIXED = "not_fixed"  # the problem is still there
    CAME_BACK = "came_back"  # it returned during the warranty
    DAMAGED = "damaged"  # something else broke or went missing
    OVERCHARGED = "overcharged"  # charged more than agreed
    OTHER = "other"


class DisputeStatus(StrEnum):
    OPEN = "open"
    RESOLVED = "resolved"  # an administrator decided (see DisputeOutcome)
    WITHDRAWN = "withdrawn"  # the customer closed it


class DisputeOutcome(StrEnum):
    REDO = "redo"  # the technician repairs it again at no cost
    REFUND = "refund"  # the job's amount is returned to the customer and leaves the technician's earnings
    NO_ACTION = "no_action"  # the claim wasn't upheld


class PaymentStatus(StrEnum):
    PENDING = "pending"  # waiting for the customer to approve on their phone
    SUCCEEDED = "succeeded"  # Koresha holds the money until the repair is confirmed
    FAILED = "failed"  # declined, timed out or insufficient funds
    REFUND_DUE = "refund_due"  # a dispute ended in a refund; an administrator sends it back
    REFUNDED = "refunded"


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
