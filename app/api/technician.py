"""The signed-in technician's own workspace: profile, services, earnings, payouts."""

from datetime import timedelta

from fastapi import APIRouter, HTTPException, status
from sqlalchemy import func, select

from app import schemas as s
from app.core.config import get_settings
from app.core.deps import DB, CurrentTechnician, parse_uuid
from app.core.enums import DisputeOutcome, DisputeStatus, NotificationKind, PaymentStatus, PayoutStatus, RequestStatus, VerificationStatus
from app.core.security import aware, utcnow
from app.models import Dispute, Payment, Payout, RepairRequest, TechnicianProfile, TechnicianService
from app.services import payments
from app.services.accounts import check_categories
from app.services.availability import validate_hours
from app.services.core import (
    announce_if_onboarded,
    cents,
    dollars,
    money_label,
    notify,
    notify_admins,
    technician_detail,
    with_unique_number,
)
from app.services.media import MediaUploadError, parse_photo, store_profile_photo
from app.services.reminders import format_when
from app.services.renewals import REMIND_BEFORE

router = APIRouter(prefix="/technician/me", tags=["technician workspace"])


def _self_out(db: DB, tech: TechnicianProfile) -> s.TechnicianSelfOut:
    return s.TechnicianSelfOut(
        **technician_detail(db, tech, review_limit=5),
        profile_id=str(tech.id),
        business_name=tech.business_name,
        instant_booking=tech.instant_booking,
        verification_status=tech.verification_status,
        verification_note=tech.verification_note,
        payout_method=tech.payout_method,
        email_verified=tech.user.email_verified,
        has_photo=bool(tech.user.avatar_url),
        has_location=tech.has_location,
        onboarding_complete=tech.onboarding_complete,
        location_accuracy_m=tech.location_accuracy_m,
        verification_expires_at=tech.verification_expires_at,
        renewal_requested_at=tech.renewal_requested_at,
        can_renew=_can_renew(tech),
    )


def _can_renew(tech: TechnicianProfile) -> bool:
    return (
        tech.verification_status == VerificationStatus.VERIFIED
        and tech.renewal_requested_at is None
        and tech.verification_expires_at is not None
        and aware(tech.verification_expires_at) <= utcnow() + REMIND_BEFORE
    )


@router.post("/verification/renew", response_model=s.TechnicianSelfOut)
def request_renewal(tech: CurrentTechnician, db: DB):
    """Ask for next year's check while the badge is still valid, so it never disappears."""
    if not _can_renew(tech):
        raise HTTPException(status.HTTP_409_CONFLICT, "You can renew during the last 30 days of your verification")
    tech.renewal_requested_at = tech.verification_submitted_at = utcnow()
    notify_admins(
        db,
        NotificationKind.VERIFICATION,
        "Verification to renew",
        f"{tech.user.name} asked for their yearly check.",
        "/admin/dashboard?section=verifications",
    )
    db.commit()
    db.refresh(tech)
    return _self_out(db, tech)


@router.get("", response_model=s.TechnicianSelfOut)
def get_me(tech: CurrentTechnician, db: DB):
    return _self_out(db, tech)


@router.put("/photo", response_model=s.TechnicianSelfOut)
def upload_photo(data: s.PhotoIn, tech: CurrentTechnician, db: DB):
    photo = parse_photo(data.image)
    was_complete = tech.onboarding_complete
    try:
        tech.user.avatar_url = store_profile_photo(str(tech.user_id), photo)
    except MediaUploadError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "We couldn't save the photo right now. Try again shortly.") from exc
    announce_if_onboarded(db, tech, was_complete)
    db.commit()
    db.refresh(tech)
    return _self_out(db, tech)


@router.put("/hours", response_model=s.TechnicianSelfOut)
def save_hours(data: s.WorkingHoursIn, tech: CurrentTechnician, db: DB):
    try:
        tech.working_hours = validate_hours(data.hours)
    except ValueError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc
    db.commit()
    db.refresh(tech)
    return _self_out(db, tech)


@router.put("/location", response_model=s.TechnicianSelfOut)
def save_location(data: s.LocationIn, tech: CurrentTechnician, db: DB):
    """Workplace coordinates from the browser's geolocation (shared with the technician's consent)."""
    if data.latitude == 0 and data.longitude == 0:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "That location looks invalid. Try again outdoors or near a window.")
    was_complete = tech.onboarding_complete
    tech.latitude = round(data.latitude, 6)
    tech.longitude = round(data.longitude, 6)
    tech.location_accuracy_m = round(data.accuracy, 1) if data.accuracy is not None else None
    tech.location_recorded_at = utcnow()
    announce_if_onboarded(db, tech, was_complete)
    db.commit()
    db.refresh(tech)
    return _self_out(db, tech)


@router.patch("", response_model=s.TechnicianSelfOut)
def update_me(data: s.TechnicianSelfUpdateIn, tech: CurrentTechnician, db: DB):
    fields = data.model_dump(exclude_unset=True)
    if fields.get("categories") is not None:
        check_categories(db, fields["categories"])
    mapping = {"categories": "category_slugs"}
    for key, value in fields.items():
        if key in ("skills", "languages", "categories") and value is not None:
            value = [v.strip() for v in value if v and v.strip()]
        if key == "service_modes" and value is not None:
            if not value:
                raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Offer at least one service mode")
            value = [m.value if hasattr(m, "value") else m for m in value]
        setattr(tech, mapping.get(key, key), value)
    db.commit()
    db.refresh(tech)
    return _self_out(db, tech)


@router.put("/payout-method", response_model=s.TechnicianSelfOut)
def set_payout_method(data: s.PayoutMethodIn, tech: CurrentTechnician, db: DB):
    """Where withdrawals are sent, e.g. "MTN MoMo · 0788 123 456"."""
    method = data.label.strip()
    if tech.payout_method and method != tech.payout_method:
        tech.payout_method_changed_at = utcnow()
        hours = get_settings().payout_change_hold_hours
        # Someone who got into the account would change this first: tell its owner.
        notify(
            db,
            tech.user_id,
            NotificationKind.PAYOUT,
            "Your payout method was changed",
            f"Withdrawals go to {method}, starting in {hours} hours. If this wasn't you, change your password and contact Koresha.",
            "/technician/dashboard?section=earnings",
            email=True,
        )
    tech.payout_method = method
    db.commit()
    db.refresh(tech)
    return _self_out(db, tech)


def _next_sort(db: DB, tech: TechnicianProfile) -> int:
    return (db.scalar(select(func.max(TechnicianService.sort_order)).where(TechnicianService.technician_id == tech.id)) or 0) + 1


@router.post("/services", response_model=s.TechnicianSelfOut, status_code=status.HTTP_201_CREATED)
def add_service(data: s.ServiceIn, tech: CurrentTechnician, db: DB):
    if data.category is not None:
        check_categories(db, [data.category])
    if len(tech.services) >= 30:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "You can list up to 30 services")
    db.add(
        TechnicianService(
            technician_id=tech.id,
            name=data.name,
            price_cents=cents(data.price),
            duration=data.duration.strip(),
            category_slug=data.category,
            sort_order=_next_sort(db, tech),
        )
    )
    db.commit()
    db.refresh(tech)
    return _self_out(db, tech)


def _own_service(db: DB, tech: TechnicianProfile, service_id: str) -> TechnicianService:
    service = db.get(TechnicianService, parse_uuid(service_id, "Service"))
    if service is None or service.technician_id != tech.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Service not found")
    return service


@router.put("/services/{service_id}", response_model=s.TechnicianSelfOut)
def update_service(service_id: str, data: s.ServiceIn, tech: CurrentTechnician, db: DB):
    service = _own_service(db, tech, service_id)
    if data.category is not None:
        check_categories(db, [data.category])
    service.name, service.price_cents, service.duration = data.name, cents(data.price), data.duration.strip()
    service.price_note = None
    if data.category is not None:
        service.category_slug = data.category
    db.commit()
    db.refresh(tech)
    return _self_out(db, tech)


@router.delete("/services/{service_id}", response_model=s.TechnicianSelfOut)
def delete_service(service_id: str, tech: CurrentTechnician, db: DB):
    db.delete(_own_service(db, tech, service_id))
    db.commit()
    db.refresh(tech)
    return _self_out(db, tech)


# ----------------------------------------------------------------------- earnings


def _net(gross_cents: int) -> int:
    return gross_cents * (100 - get_settings().platform_fee_percent) // 100


def _month_start(dt, months_back: int = 0):
    year, month = dt.year, dt.month - months_back
    while month <= 0:
        month += 12
        year -= 1
    return dt.replace(year=year, month=month, day=1, hour=0, minute=0, second=0, microsecond=0)


def is_settled(completed_at, confirmed_at, now) -> bool:
    """A completed job is payable once the customer confirms it, or after the auto-confirm period."""
    return confirmed_at is not None or aware(completed_at) <= now - timedelta(days=get_settings().auto_confirm_days)


def _paused_until(tech: TechnicianProfile):
    if tech.payout_method_changed_at is None:
        return None
    until = aware(tech.payout_method_changed_at) + timedelta(hours=get_settings().payout_change_hold_hours)
    return until if until > utcnow() else None


def _earnings(db: DB, tech: TechnicianProfile) -> s.EarningsOut:
    rows = db.execute(
        select(RepairRequest.id, RepairRequest.completed_at, RepairRequest.confirmed_at, RepairRequest.estimate_cents).where(
            RepairRequest.technician_id == tech.id, RepairRequest.status == RequestStatus.COMPLETED, RepairRequest.completed_at.is_not(None)
        )
    ).all()
    # Refunded jobs don't count; jobs under an open dispute, or waiting
    # for a free second repair, are held until that is settled.
    disputes = db.execute(
        select(Dispute.request_id, Dispute.status, Dispute.outcome, Dispute.redone_at).where(Dispute.request_id.in_([r.id for r in rows]))
    ).all()
    refunded = {d.request_id for d in disputes if d.outcome == DisputeOutcome.REFUND}
    held = {d.request_id for d in disputes if d.status == DisputeStatus.OPEN or (d.outcome == DisputeOutcome.REDO and d.redone_at is None)}
    kept = [r for r in rows if r.id not in refunded]
    now = utcnow()
    jobs = [(aware(r.completed_at), _net(r.estimate_cents)) for r in kept]
    # Koresha only owes what it collected: repairs paid in cash went straight to the technician. If cash
    # jobs may be withdrawn, that ends with the first online payment (older balances stay).
    payable = kept
    cash_counts = get_settings().cash_jobs_withdrawable
    if payments.enabled() or not cash_counts:
        paid = set(
            db.scalars(
                select(Payment.request_id)
                .join(RepairRequest, RepairRequest.id == Payment.request_id)
                .where(RepairRequest.technician_id == tech.id, Payment.status == PaymentStatus.SUCCEEDED)
            )
        )
        started = db.scalar(select(func.min(Payment.created_at)))
        payable = [r for r in kept if r.id in paid or (cash_counts and (started is None or aware(r.completed_at) < aware(started)))]
    settled = sum(_net(r.estimate_cents) for r in payable if r.id not in held and is_settled(r.completed_at, r.confirmed_at, now))
    awaiting = sum(_net(r.estimate_cents) for r in payable) - settled

    monthly = []
    for back in range(5, -1, -1):
        start, end = _month_start(now, back), _month_start(now, back - 1) if back else now + timedelta(days=1)
        in_month = [a for at, a in jobs if start <= at < end]
        monthly.append(s.EarningsPoint(label=start.strftime("%b"), earnings=dollars(sum(in_month)), jobs=len(in_month)))

    week_start = (now - timedelta(days=now.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
    weekly = []
    for i in range(7):
        day = week_start + timedelta(days=i)
        in_day = [a for at, a in jobs if day <= at < day + timedelta(days=1)]
        weekly.append(s.EarningsPoint(label=day.strftime("%a"), earnings=dollars(sum(in_day)), jobs=len(in_day)))

    payouts = db.scalars(select(Payout).where(Payout.technician_id == tech.id).order_by(Payout.created_at.desc())).all()
    lifetime = sum(a for _, a in jobs)
    # Rejected payouts give their amount back to the balance.
    paid_out = sum(p.amount_cents for p in payouts if p.status != PayoutStatus.REJECTED)
    pending = sum(p.amount_cents for p in payouts if p.status == PayoutStatus.PENDING)
    this_month = [a for at, a in jobs if at >= _month_start(now)]
    last_month = [a for at, a in jobs if _month_start(now, 1) <= at < _month_start(now)]
    return s.EarningsOut(
        available_balance=dollars(max(settled - paid_out, 0)),
        awaiting_confirmation=dollars(awaiting),
        auto_confirm_days=get_settings().auto_confirm_days,
        pending_payouts=dollars(pending),
        lifetime_earnings=dollars(lifetime),
        this_month=dollars(sum(this_month)),
        last_month=dollars(sum(last_month)),
        jobs_this_month=len(this_month),
        average_job_value=dollars(lifetime // len(jobs)) if jobs else 0,
        platform_fee_percent=get_settings().platform_fee_percent,
        cash_jobs_withdrawable=cash_counts,
        withdrawals_paused_until=_paused_until(tech),
        monthly=monthly,
        weekly=weekly,
        payouts=[
            s.PayoutOut(
                id=str(p.id),
                code=f"PO-{p.number}",
                created_at=p.created_at,
                jobs=p.jobs,
                amount=dollars(p.amount_cents),
                method=p.method,
                status=p.status,
                processed_at=p.processed_at,
                reference=p.reference,
            )
            for p in payouts
        ],
    )


@router.get("/earnings", response_model=s.EarningsOut)
def earnings(tech: CurrentTechnician, db: DB):
    return _earnings(db, tech)


@router.post("/payouts", response_model=s.EarningsOut, status_code=status.HTTP_201_CREATED)
def withdraw(data: s.WithdrawIn, tech: CurrentTechnician, db: DB):
    # Lock the profile row so concurrent withdrawals cannot both pass the balance check.
    db.scalar(select(TechnicianProfile.id).where(TechnicianProfile.id == tech.id).with_for_update())
    current = _earnings(db, tech)
    if not tech.payout_method:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Add a payout method first")
    if until := _paused_until(tech):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"Your payout account just changed, so withdrawals are paused until {format_when(until)} to protect you",
        )
    if data.amount > current.available_balance:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Amount exceeds your available balance")
    last_payout = db.scalar(select(func.max(Payout.created_at)).where(Payout.technician_id == tech.id))
    since = aware(last_payout) if last_payout else None
    jobs = (
        db.scalar(
            select(func.count(RepairRequest.id)).where(
                RepairRequest.technician_id == tech.id,
                RepairRequest.status == RequestStatus.COMPLETED,
                *([RepairRequest.completed_at > since] if since else []),
            )
        )
        or 0
    )
    with_unique_number(
        db,
        Payout,
        lambda n: Payout(
            number=n,
            technician_id=tech.id,
            amount_cents=cents(data.amount),
            jobs=jobs,
            method=tech.payout_method,
            status=PayoutStatus.PENDING,
        ),
    )
    notify(
        db,
        tech.user_id,
        NotificationKind.PAYOUT,
        "Payout initiated",
        f"{money_label(cents(data.amount))} to {tech.payout_method}. An administrator will send it shortly.",
        "/technician/dashboard?section=earnings",
    )
    notify_admins(
        db,
        NotificationKind.PAYOUT,
        "Payout requested",
        f"{tech.user.name} asked for {money_label(cents(data.amount))} to {tech.payout_method}.",
        "/admin/dashboard?section=payouts",
    )
    db.commit()
    return _earnings(db, tech)
