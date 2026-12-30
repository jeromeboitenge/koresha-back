"""Mobile Money payments for repairs (see app/services/payments.py for the providers)."""

from datetime import timedelta

from fastapi import APIRouter, HTTPException, Query, Request, status
from sqlalchemy import select

from app import schemas as s
from app.api.requests import load_request
from app.core.deps import DB, AdminUser, CurrentUser, VerifiedCustomer, parse_uuid
from app.core.enums import ActivityTone, NotificationKind, PaymentStatus, RequestStatus, UserRole
from app.core.ratelimit import limiter
from app.core.security import aware, utcnow
from app.models import Payment, RepairRequest
from app.services import payments as provider
from app.services.core import log_activity, money_label, notify, payment_out, with_unique_number
from app.services.settlement import PAID, REPLACED, UNREACHABLE, apply_result, has_payment

router = APIRouter(tags=["payments"])

PAYABLE = (RequestStatus.ACCEPTED, RequestStatus.IN_PROGRESS, RequestStatus.COMPLETED)
# A second tap shouldn't send a second prompt to the phone.
RETRY_AFTER = timedelta(seconds=30)


def _can_see(payment: Payment, user) -> bool:
    req = payment.request
    return user.role == UserRole.ADMIN or req.customer_id == user.id or req.technician.user_id == user.id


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
    req = load_request(db, request_id, user, lock=True)
    if req.customer_id != user.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Request not found")
    if req.status not in PAYABLE:
        raise HTTPException(status.HTTP_409_CONFLICT, "You can pay once the technician accepts the request")
    if req.estimate_cents <= 0:
        raise HTTPException(status.HTTP_409_CONFLICT, "Wait for the technician's quote before paying")
    if has_payment(db, req, *PAID):
        raise HTTPException(status.HTTP_409_CONFLICT, "This repair is already paid")
    try:
        phone = provider.normalize_phone(data.phone)
    except ValueError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc

    # A new attempt replaces one still waiting for approval, unless that one just went through. If it
    # is approved later anyway, the scheduled reconciliation notices and refunds the extra payment.
    waiting = select(Payment).where(Payment.request_id == req.id, Payment.status == PaymentStatus.PENDING)
    for old in db.scalars(waiting).unique().all():
        if utcnow() - aware(old.created_at) < RETRY_AFTER:
            raise HTTPException(status.HTTP_409_CONFLICT, "Approve the payment on your phone, or wait a moment before trying again")
        if old.provider_reference:
            try:
                apply_result(db, old, provider.check_payment(old.provider_reference))
            except provider.PaymentError:
                pass  # can't tell right now; reconciled later
        if old.status == PaymentStatus.SUCCEEDED:
            db.commit()
            return payment_out(old)
        if old.status == PaymentStatus.PENDING:
            old.status = PaymentStatus.FAILED
            old.failure_reason = REPLACED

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
            provider_reference=provider.new_reference(),
        ),
    )
    # Saved before the customer is charged: a crash or timeout from here on can't lose the payment.
    db.commit()
    try:
        result = provider.request_payment(
            reference=payment.provider_reference or "",
            amount=round(req.estimate_cents / 100),
            currency="RWF",
            phone=phone,
            external_id=payment.code,
            note=f"Koresha {req.code}",
        )
    except provider.PaymentError as exc:
        payment.status = PaymentStatus.FAILED
        payment.failure_reason = UNREACHABLE  # it may still have gone through: checked again later
        db.commit()
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "The payment service is not responding. Try again shortly.") from exc
    apply_result(db, payment, result)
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
            apply_result(db, payment, provider.check_payment(payment.provider_reference))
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
    db.refresh(payment, ["status"], with_for_update={"of": Payment})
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
