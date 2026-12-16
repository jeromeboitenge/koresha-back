"""Mobile Money payments for repairs (see app/services/payments.py for the providers)."""

from fastapi import APIRouter, HTTPException, Query, Request, status
from sqlalchemy import select

from app import schemas as s
from app.api.requests import load_request
from app.core.deps import DB, AdminUser, CurrentUser, VerifiedCustomer, parse_uuid
from app.core.enums import ActivityTone, NotificationKind, PaymentStatus, RequestStatus, UserRole
from app.core.ratelimit import limiter
from app.core.security import utcnow
from app.models import Payment, RepairRequest
from app.services import payments as provider
from app.services.core import log_activity, money_label, notify, notify_admins, payment_out, with_unique_number

router = APIRouter(tags=["payments"])

PAYABLE = (RequestStatus.ACCEPTED, RequestStatus.IN_PROGRESS, RequestStatus.COMPLETED)
PAID = (PaymentStatus.SUCCEEDED, PaymentStatus.REFUND_DUE, PaymentStatus.REFUNDED)


def _can_see(payment: Payment, user) -> bool:
    req = payment.request
    return user.role == UserRole.ADMIN or req.customer_id == user.id or req.technician.user_id == user.id


def _mark_paid(db: DB, payment: Payment) -> None:
    req = payment.request
    payment.status = PaymentStatus.SUCCEEDED
    payment.paid_at = utcnow()
    amount = money_label(payment.amount_cents)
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


def _apply(db: DB, payment: Payment, result: provider.ChargeResult) -> None:
    if result.status == "succeeded" and payment.status == PaymentStatus.PENDING:
        _mark_paid(db, payment)
    elif result.status == "failed" and payment.status == PaymentStatus.PENDING:
        payment.status = PaymentStatus.FAILED
        payment.failure_reason = (result.reason or "declined")[:300]


@router.get("/payments/config", response_model=s.PaymentsConfigOut)
def payments_config():
    name = provider.provider()
    return s.PaymentsConfigOut(enabled=provider.enabled(), provider=name, label=provider.PROVIDER_LABELS.get(name, ""))


@router.post("/requests/{request_id}/payments", response_model=s.PaymentOut, status_code=status.HTTP_201_CREATED)
@limiter.limit("10/hour")
def pay(request: Request, request_id: str, data: s.PaymentIn, user: VerifiedCustomer, db: DB):
    """Ask the customer's phone to approve a Mobile Money payment of the repair's price."""
    if not provider.enabled():
        raise HTTPException(status.HTTP_409_CONFLICT, "Online payments are not available yet. Pay the technician directly.")
    req = load_request(db, request_id, user)
    if req.customer_id != user.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Request not found")
    if req.status not in PAYABLE:
        raise HTTPException(status.HTTP_409_CONFLICT, "You can pay once the technician accepts the request")
    if req.estimate_cents <= 0:
        raise HTTPException(status.HTTP_409_CONFLICT, "Wait for the technician's quote before paying")
    if db.scalar(select(Payment.id).where(Payment.request_id == req.id, Payment.status.in_(PAID))):
        raise HTTPException(status.HTTP_409_CONFLICT, "This repair is already paid")
    try:
        phone = provider.normalize_phone(data.phone)
    except ValueError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc

    # A new attempt replaces one still waiting for approval.
    for old in db.scalars(select(Payment).where(Payment.request_id == req.id, Payment.status == PaymentStatus.PENDING)):
        old.status = PaymentStatus.FAILED
        old.failure_reason = "replaced by a new attempt"

    payment = with_unique_number(
        db,
        Payment,
        lambda n: Payment(
            number=n,
            request_id=req.id,
            customer_id=user.id,
            amount_cents=req.estimate_cents,
            currency="RWF",
            provider=provider.provider(),
            phone=phone,
            status=PaymentStatus.PENDING,
        ),
    )
    try:
        result = provider.request_payment(
            amount=round(req.estimate_cents / 100),
            currency="RWF",
            phone=phone,
            external_id=payment.code,
            note=f"Koresha {req.code}",
        )
    except provider.PaymentError as exc:
        payment.status = PaymentStatus.FAILED
        payment.failure_reason = "the payment service could not be reached"
        db.commit()
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "The payment service is not responding. Try again shortly.") from exc
    payment.provider_reference = result.reference
    _apply(db, payment, result)
    db.commit()
    db.refresh(payment)
    return payment_out(payment)


@router.get("/payments/{payment_id}", response_model=s.PaymentOut)
def get_payment(payment_id: str, user: CurrentUser, db: DB):
    """The payment, checking with the provider while it waits for the customer's approval."""
    payment = db.get(Payment, parse_uuid(payment_id, "Payment"))
    if payment is None or not _can_see(payment, user):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Payment not found")
    if payment.status == PaymentStatus.PENDING and payment.provider_reference:
        try:
            _apply(db, payment, provider.check_payment(payment.provider_reference))
            db.commit()
        except provider.PaymentError:
            db.rollback()  # still pending; the next check retries
    return payment_out(payment)


@router.get("/admin/payments", response_model=list[s.PaymentOut])
def admin_payments(_: AdminUser, db: DB, status_filter: PaymentStatus | None = Query(default=None, alias="status")):
    stmt = select(Payment).join(RepairRequest, RepairRequest.id == Payment.request_id).order_by(Payment.created_at.desc())
    if status_filter:
        stmt = stmt.where(Payment.status == status_filter)
    return [payment_out(p) for p in db.scalars(stmt.limit(200)).unique()]


@router.post("/admin/payments/{payment_id}/refunded", response_model=s.PaymentOut)
def record_refund(payment_id: str, data: s.PaymentRefundIn, admin: AdminUser, db: DB):
    """The administrator sent the money back (after a dispute decided on a refund)."""
    payment = db.get(Payment, parse_uuid(payment_id, "Payment"))
    if payment is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Payment not found")
    if payment.status != PaymentStatus.REFUND_DUE:
        raise HTTPException(status.HTTP_409_CONFLICT, "Only payments marked for refund can be refunded")
    payment.status = PaymentStatus.REFUNDED
    payment.refunded_at = utcnow()
    payment.refund_reference = data.reference.strip()
    req = payment.request
    notify(
        db,
        req.customer_id,
        NotificationKind.PAYOUT,
        f"Refund sent for {req.code}",
        f"{money_label(payment.amount_cents)} was sent back to your Mobile Money ({payment.refund_reference}).",
        "/customer/dashboard?section=requests",
        email=True,
    )
    detail = f"{payment.code} refunded ({payment.refund_reference})."
    log_activity(db, "payment.refunded", "Refund sent", detail, ActivityTone.AMBER, admin.id)
    db.commit()
    db.refresh(payment)
    return payment_out(payment)


def mark_refund_due(db: DB, req: RepairRequest) -> None:
    """A dispute on this repair ended in a refund: flag its payment for the administrators."""
    for payment in db.scalars(select(Payment).where(Payment.request_id == req.id, Payment.status == PaymentStatus.SUCCEEDED)):
        payment.status = PaymentStatus.REFUND_DUE
        notify_admins(
            db,
            NotificationKind.PAYOUT,
            f"Refund to send: {payment.code}",
            f"{money_label(payment.amount_cents)} to {payment.phone} for {req.code}.",
            "/admin/dashboard?section=payments",
        )
