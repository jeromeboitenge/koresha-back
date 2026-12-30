"""What happens to a repair's money and bookings when it is paid, cancelled or refunded.

Every change to a payment first locks its repair request, so a cancellation, a new payment attempt
and a late approval from the provider can't step on each other.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta

from sqlalchemy import and_, or_, select, update
from sqlalchemy.orm import Session

from app.core.enums import ActivityTone, AppointmentStatus, NotificationKind, PaymentStatus, RequestStatus
from app.core.security import utcnow
from app.models import Appointment, Payment, RepairRequest
from app.services import payments as provider
from app.services.core import log_activity, money_label, notify, notify_admins

log = logging.getLogger("koresha.settlement")

# We gave up on these attempts, but the customer may still have approved the prompt on their phone,
# so the provider is asked again (reconcile_payments) until it gives a final answer.
REPLACED = "replaced by a new attempt"
REPAIR_CLOSED = "the repair was cancelled"
UNREACHABLE = "the payment service could not be reached"
NO_ANSWER = "the payment service never confirmed it"
UNCERTAIN = (REPLACED, REPAIR_CLOSED, UNREACHABLE)
PAID = (PaymentStatus.SUCCEEDED, PaymentStatus.REFUND_DUE, PaymentStatus.REFUNDED)
CLOSED = (RequestStatus.CANCELLED, RequestStatus.DECLINED)

RECONCILE_FOR = timedelta(days=2)
RECONCILE_BATCH = 50


def lock_request(db: Session, request_id: uuid.UUID) -> RepairRequest:
    """Lock and reload one repair request until the transaction ends."""
    return db.scalars(
        select(RepairRequest)
        .where(RepairRequest.id == request_id)
        .with_for_update(of=RepairRequest)
        .execution_options(populate_existing=True)
    ).one()


def has_payment(db: Session, req: RepairRequest, *statuses: PaymentStatus) -> bool:
    return db.scalar(select(Payment.id).where(Payment.request_id == req.id, Payment.status.in_(statuses)).limit(1)) is not None


def _refund_due(db: Session, payment: Payment, req: RepairRequest, why: str) -> None:
    payment.status = PaymentStatus.REFUND_DUE
    amount = money_label(payment.amount_cents)
    notify_admins(
        db,
        NotificationKind.PAYOUT,
        f"Refund to send: {payment.code}",
        f"{amount} to {payment.phone} for {req.code} ({why}).",
        "/admin/dashboard?section=payments",
    )
    log_activity(db, "payment.refund_due", "Refund to send", f"{payment.code}: {amount} for {req.code} ({why}).", ActivityTone.AMBER)


def mark_refund_due(db: Session, req: RepairRequest, why: str = "a dispute ended in a refund") -> int:
    """Flag the repair's payment for the administrators to send back. Returns how many were flagged."""
    paid = db.scalars(select(Payment).where(Payment.request_id == req.id, Payment.status == PaymentStatus.SUCCEEDED)).unique().all()
    for payment in paid:
        _refund_due(db, payment, req, why)
    return len(paid)


def close_request(db: Session, req: RepairRequest) -> None:
    """A repair was cancelled or declined: free its booked times and give back the customer's money (no commit)."""
    db.execute(
        update(Appointment)
        .where(Appointment.request_id == req.id, Appointment.status == AppointmentStatus.SCHEDULED)
        .values(status=AppointmentStatus.CANCELLED)
    )
    db.execute(
        update(Payment)
        .where(Payment.request_id == req.id, Payment.status == PaymentStatus.PENDING)
        .values(status=PaymentStatus.FAILED, failure_reason=REPAIR_CLOSED)
    )
    if mark_refund_due(db, req, REPAIR_CLOSED):
        notify(
            db,
            req.customer_id,
            NotificationKind.PAYOUT,
            f"Your payment for {req.code} will be refunded",
            "The repair was cancelled, so Koresha is sending your money back to your Mobile Money.",
            "/customer/dashboard?section=requests",
            email=True,
        )


def _received(db: Session, payment: Payment, req: RepairRequest) -> None:
    amount = money_label(payment.amount_cents)
    already_paid = has_payment(db, req, *PAID)  # by another attempt; this one isn't marked yet
    payment.paid_at = utcnow()
    payment.failure_reason = None
    # An abandoned attempt can be approved after a new price was agreed; the technician is owed the new one.
    price_changed = payment.amount_cents != req.estimate_cents
    if req.status in CLOSED or already_paid or price_changed:
        why = "paid twice" if already_paid else REPAIR_CLOSED if req.status in CLOSED else "the price changed since"
        _refund_due(db, payment, req, why)
        notify(
            db,
            req.customer_id,
            NotificationKind.PAYOUT,
            f"Your payment for {req.code} will be refunded",
            f"We received {amount}, but {'this repair was already paid' if already_paid else why}. Koresha is sending it back.",
            "/customer/dashboard?section=requests",
            email=True,
        )
        return
    payment.status = PaymentStatus.SUCCEEDED
    notify(
        db,
        req.customer_id,
        NotificationKind.PAYOUT,
        f"Payment received for {req.code}",
        f"{amount}. Koresha holds it and pays the technician once you confirm the repair.",
        "/customer/dashboard?section=requests",
    )
    notify(
        db,
        req.technician.user_id,
        NotificationKind.PAYOUT,
        f"{req.customer.first_name} paid for {req.code}",
        f"{amount} through Mobile Money. It reaches your balance once the repair is confirmed.",
        "/technician/dashboard?section=jobs",
    )
    log_activity(db, "payment.succeeded", "Payment received", f"{payment.code}: {amount} for {req.code}.", ActivityTone.GREEN)


def is_undecided(payment: Payment) -> bool:
    """Whether the provider's answer can still change this payment."""
    return payment.status == PaymentStatus.PENDING or (payment.status == PaymentStatus.FAILED and payment.failure_reason in UNCERTAIN)


def apply_result(db: Session, payment: Payment, result: provider.ChargeResult) -> None:
    """Record the provider's answer once, even if several checks run at the same time (no commit)."""
    req = lock_request(db, payment.request_id)
    db.refresh(payment, ["status", "failure_reason"])
    if not is_undecided(payment):
        return
    if result.status == "succeeded":
        _received(db, payment, req)
    elif result.status == "failed":
        payment.status = PaymentStatus.FAILED
        payment.failure_reason = (result.reason or "declined")[:300]


def reconcile_payments(db: Session, now: datetime | None = None) -> int:
    """Ask the provider about payments without a final answer, so money is never taken unnoticed (for
    example when the customer closes the page before approving). Commits. Returns how many were settled."""
    if not provider.enabled():
        return 0
    now = now or utcnow()
    # Stop waiting for attempts the provider never answered, so they don't hold up the price for ever.
    db.execute(
        update(Payment)
        .where(Payment.status == PaymentStatus.PENDING, Payment.created_at < now - RECONCILE_FOR)
        .values(status=PaymentStatus.FAILED, failure_reason=NO_ANSWER)
    )
    db.commit()
    waiting = db.scalars(
        select(Payment)
        .where(
            Payment.provider_reference.is_not(None),
            Payment.created_at >= now - RECONCILE_FOR,
            or_(
                Payment.status == PaymentStatus.PENDING,
                and_(Payment.status == PaymentStatus.FAILED, Payment.failure_reason.in_(UNCERTAIN)),
            ),
        )
        .order_by(Payment.created_at)
        .limit(RECONCILE_BATCH)
    ).all()
    settled = 0
    for payment in waiting:
        try:
            result = provider.check_payment(payment.provider_reference or "")
            if result.status == "pending":
                continue
            apply_result(db, payment, result)
            db.commit()
            settled += 1
        except provider.PaymentError:
            db.rollback()  # asked again on the next run
        except Exception:
            db.rollback()
            log.exception("Could not settle payment %s", payment.id)
    return settled
