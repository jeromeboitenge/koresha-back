"""Business reports for administrators, and CSV exports of the main records."""

import csv
import io
from datetime import timedelta

from fastapi import APIRouter, HTTPException, Query, status
from fastapi.responses import StreamingResponse
from sqlalchemy import select

from app import schemas as s
from app.core.config import get_settings
from app.core.deps import DB, AdminUser
from app.core.enums import ActivityTone, DisputeOutcome, PaymentStatus, RequestStatus
from app.core.security import aware, utcnow
from app.models import Dispute, Payment, Payout, RepairRequest, User
from app.services.core import dollars, log_activity
from app.services.samples import is_sample, samples_are_live

router = APIRouter(prefix="/admin/reports", tags=["admin reports"])

CLOSED = (RequestStatus.COMPLETED, RequestStatus.CANCELLED, RequestStatus.DECLINED)


def _hours(delta: timedelta) -> float:
    return round(delta.total_seconds() / 3600, 1)


@router.get("", response_model=s.ReportOut)
def report(_: AdminUser, db: DB, days: int = Query(default=30, ge=7, le=365)):
    """Key figures for the last `days` days, and how each technician performed."""
    since = utcnow() - timedelta(days=days)
    fee = get_settings().platform_fee_percent
    reqs = db.scalars(select(RepairRequest).where(RepairRequest.created_at >= since)).unique().all()
    completed = [r for r in reqs if r.status == RequestStatus.COMPLETED]
    closed = [r for r in reqs if r.status in CLOSED]
    cancelled = [r for r in reqs if r.status in (RequestStatus.CANCELLED, RequestStatus.DECLINED)]
    accept_times = [aware(r.accepted_at) - aware(r.created_at) for r in reqs if r.accepted_at and r.post_id is None]
    disputes = db.scalars(select(Dispute).where(Dispute.created_at >= since)).unique().all()
    refunded = {d.request_id for d in disputes if d.outcome == DisputeOutcome.REFUND}
    payments = db.scalars(select(Payment).where(Payment.created_at >= since)).unique().all()
    gross = sum(r.estimate_cents for r in completed if r.id not in refunded)

    by_tech: dict = {}
    for r in reqs:
        row = by_tech.setdefault(
            r.technician_id, {"tech": r.technician, "requests": 0, "completed": 0, "gross": 0, "accept": [], "disputes": 0}
        )
        row["requests"] += 1
        if r.status == RequestStatus.COMPLETED:
            row["completed"] += 1
            if r.id not in refunded:
                row["gross"] += r.estimate_cents
        if r.accepted_at and r.post_id is None:
            row["accept"].append(aware(r.accepted_at) - aware(r.created_at))
    for d in disputes:
        if d.request.technician_id in by_tech:
            by_tech[d.request.technician_id]["disputes"] += 1

    technicians = sorted(
        (
            s.TechnicianReportRow(
                slug=row["tech"].slug,
                name=row["tech"].user.name,
                requests=row["requests"],
                completed=row["completed"],
                gross=dollars(row["gross"]),
                rating=float(row["tech"].rating_average or 0),
                average_accept_hours=_hours(sum(row["accept"], timedelta()) / len(row["accept"])) if row["accept"] else None,
                disputes=row["disputes"],
            )
            for row in by_tech.values()
            # Sample profiles don't count on the live site (as in the public statistics).
            if samples_are_live() or not is_sample(row["tech"].user)
        ),
        key=lambda t: (-t.gross, -t.completed),
    )
    return s.ReportOut(
        days=days,
        requests=len(reqs),
        completed=len(completed),
        completion_rate=round(len(completed) / len(closed) * 100, 1) if closed else 0.0,
        cancellation_rate=round(len(cancelled) / len(closed) * 100, 1) if closed else 0.0,
        gross_volume=dollars(gross),
        platform_fees=dollars(gross * fee // 100),
        average_job_value=dollars(gross // len(completed)) if completed else 0.0,
        average_accept_hours=_hours(sum(accept_times, timedelta()) / len(accept_times)) if accept_times else None,
        disputes=len(disputes),
        dispute_rate=round(len(disputes) / len(completed) * 100, 1) if completed else 0.0,
        payments_collected=dollars(sum(p.amount_cents for p in payments if p.status == PaymentStatus.SUCCEEDED)),
        technicians=technicians,
    )


# ------------------------------------------------------------------------------- CSV


def _requests(db: DB):
    yield ["Code", "Created", "Status", "Customer", "Technician", "Device", "Service", "Category", "Price (RWF)", "Completed", "Confirmed"]
    for r in db.scalars(select(RepairRequest).order_by(RepairRequest.created_at.desc())).unique():
        yield [
            r.code,
            r.created_at,
            r.status.value,
            r.customer.name,
            r.technician.user.name,
            r.device,
            r.service_name,
            r.category_slug,
            round(r.estimate_cents / 100),
            r.completed_at or "",
            r.confirmed_at or "",
        ]


def _users(db: DB):
    yield ["Name", "Email", "Role", "Status", "City", "Email verified", "Joined"]
    for u in db.scalars(select(User).order_by(User.created_at.desc())).unique():
        yield [u.name, u.email, u.role.value, u.status.value, u.city or "", "yes" if u.email_verified else "no", u.created_at]


def _payouts(db: DB):
    yield ["Code", "Requested", "Technician", "Amount (RWF)", "Method", "Status", "Processed", "Reference"]
    for p in db.scalars(select(Payout).order_by(Payout.created_at.desc())).unique():
        yield [
            f"PO-{p.number}",
            p.created_at,
            p.technician.user.name,
            round(p.amount_cents / 100),
            p.method,
            p.status.value,
            p.processed_at or "",
            p.reference or "",
        ]


def _payments(db: DB):
    yield ["Code", "Created", "Repair", "Customer", "Amount (RWF)", "Provider", "Status", "Paid", "Refunded", "Refund reference"]
    for p in db.scalars(select(Payment).order_by(Payment.created_at.desc())).unique():
        yield [
            p.code,
            p.created_at,
            p.request.code,
            p.request.customer.name,
            round(p.amount_cents / 100),
            p.provider,
            p.status,
            p.paid_at or "",
            p.refunded_at or "",
            p.refund_reference or "",
        ]


def _disputes(db: DB):
    yield ["Code", "Opened", "Repair", "Customer", "Technician", "Reason", "Status", "Outcome", "Resolved"]
    for d in db.scalars(select(Dispute).order_by(Dispute.created_at.desc())).unique():
        r = d.request
        yield [
            d.code,
            d.created_at,
            r.code,
            r.customer.name,
            r.technician.user.name,
            d.reason,
            d.status,
            d.outcome or "",
            d.resolved_at or "",
        ]


EXPORTS = {"requests": _requests, "users": _users, "payouts": _payouts, "payments": _payments, "disputes": _disputes}


def _safe(value) -> str:
    """Stop spreadsheet apps from running a cell as a formula (CSV injection)."""
    text = value.isoformat() if hasattr(value, "isoformat") else str(value)
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


@router.get("/export/{kind}.csv")
def export(kind: str, admin: AdminUser, db: DB):
    rows = EXPORTS.get(kind)
    if rows is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"Unknown export. Use one of: {', '.join(EXPORTS)}")
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    for row in rows(db):
        writer.writerow([_safe(v) for v in row])
    log_activity(db, "export.csv", "Data exported", f"{admin.name} downloaded {kind}.csv.", ActivityTone.BRAND, admin.id)
    db.commit()
    filename = f"koresha-{kind}-{utcnow():%Y-%m-%d}.csv"
    return StreamingResponse(
        iter(["﻿" + buffer.getvalue()]),  # BOM so Excel reads the accents correctly
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
