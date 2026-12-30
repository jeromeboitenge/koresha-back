"""Disputes and warranty claims on completed repairs.

The customer opens one before confirming a repair, or later while its warranty lasts. The technician
can answer it, and an administrator decides: repair it again (redo), refund the job, or no action.
While a dispute is open, the job's amount stays out of the technician's available balance.
"""

from fastapi import APIRouter, HTTPException, Query, Request, status
from sqlalchemy import select

from app import schemas as s
from app.api.requests import load_request
from app.core.deps import DB, AdminUser, CurrentUser, VerifiedCustomer, parse_uuid
from app.core.enums import (
    ActivityTone,
    DisputeOutcome,
    DisputeReason,
    DisputeStatus,
    NotificationKind,
    UserRole,
)
from app.core.ratelimit import limiter
from app.core.security import utcnow
from app.models import Dispute, RepairRequest, RequestUpdate, TechnicianProfile
from app.services.core import can_open_dispute, dispute_out, log_activity, notify, notify_admins, with_unique_number
from app.services.settlement import lock_request, mark_refund_due

router = APIRouter(tags=["disputes"])

REASON_TEXT = {
    DisputeReason.NOT_FIXED: "the problem isn't fixed",
    DisputeReason.CAME_BACK: "the problem came back",
    DisputeReason.DAMAGED: "something else was damaged",
    DisputeReason.OVERCHARGED: "the price wasn't what was agreed",
    DisputeReason.OTHER: "another problem",
}
OUTCOME_TEXT = {
    DisputeOutcome.REDO: "The technician will repair it again at no cost.",
    DisputeOutcome.REFUND: "The amount of this repair is refunded to the customer.",
    DisputeOutcome.NO_ACTION: "The claim wasn't upheld.",
}


def _load(db: DB, dispute_id: str) -> Dispute:
    dispute = db.get(Dispute, parse_uuid(dispute_id, "Dispute"))
    if dispute is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Dispute not found")
    return dispute


def _latest(db: DB, req: RepairRequest) -> Dispute | None:
    return db.scalar(select(Dispute).where(Dispute.request_id == req.id).order_by(Dispute.created_at.desc(), Dispute.number.desc()))


def _notify_admins(db: DB, title: str, detail: str) -> None:
    notify_admins(db, NotificationKind.SYSTEM, title, detail, "/admin/dashboard?section=disputes")


@router.post("/requests/{request_id}/dispute", response_model=s.DisputeOut, status_code=status.HTTP_201_CREATED)
@limiter.limit("10/day")
def open_dispute(request: Request, request_id: str, data: s.DisputeIn, user: VerifiedCustomer, db: DB):
    req = load_request(db, request_id, user, lock=True)
    if req.customer_id != user.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Request not found")
    if not can_open_dispute(req, _latest(db, req)):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "You can report a problem on a completed repair before confirming it, or later while its warranty lasts",
        )
    dispute = with_unique_number(
        db,
        Dispute,
        lambda n: Dispute(
            number=n, request_id=req.id, customer_id=user.id, reason=data.reason, description=data.description.strip(), status="open"
        ),
    )
    reason = REASON_TEXT[data.reason]
    db.add(RequestUpdate(request_id=req.id, author_id=user.id, text=f"You reported a problem: {reason}. Koresha will review it."))
    notify(
        db,
        req.technician.user_id,
        NotificationKind.REQUEST,
        f"{user.first_name} reported a problem with {req.code}",
        f"{reason.capitalize()}. Reply from your jobs page; Koresha will review it.",
        "/technician/dashboard?section=jobs",
        email=True,
        details=(("Repair", f"{req.code} · {req.device}"), ("Customer's description", dispute.description)),
    )
    _notify_admins(db, f"New dispute {dispute.code}", f"{req.code} · {req.device}: {reason}.")
    log_activity(db, "dispute.opened", "Dispute opened", f"{dispute.code} on {req.code}: {reason}.", ActivityTone.AMBER, user.id)
    db.commit()
    db.refresh(dispute)
    return dispute_out(dispute)


@router.get("/disputes", response_model=list[s.DisputeOut])
def list_disputes(
    user: CurrentUser,
    db: DB,
    status_filter: DisputeStatus | None = Query(default=None, alias="status"),
):
    stmt = select(Dispute).join(RepairRequest, RepairRequest.id == Dispute.request_id).order_by(Dispute.created_at.desc())
    if user.role == UserRole.CUSTOMER:
        stmt = stmt.where(Dispute.customer_id == user.id)
    elif user.role == UserRole.TECHNICIAN:
        stmt = stmt.join(TechnicianProfile, TechnicianProfile.id == RepairRequest.technician_id).where(TechnicianProfile.user_id == user.id)
    if status_filter:
        stmt = stmt.where(Dispute.status == status_filter)
    return [dispute_out(d) for d in db.scalars(stmt.limit(200)).unique()]


@router.post("/disputes/{dispute_id}/respond", response_model=s.DisputeOut)
def respond(dispute_id: str, data: s.DisputeResponseIn, user: CurrentUser, db: DB):
    dispute = _load(db, dispute_id)
    req = dispute.request
    if req.technician.user_id != user.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Dispute not found")
    if dispute.status != DisputeStatus.OPEN:
        raise HTTPException(status.HTTP_409_CONFLICT, "This dispute is closed")
    dispute.technician_response = data.text.strip()
    dispute.technician_responded_at = utcnow()
    notify(
        db,
        req.customer_id,
        NotificationKind.REQUEST,
        f"{user.first_name} answered your report on {req.code}",
        dispute.technician_response[:200],
        "/customer/dashboard?section=requests",
    )
    _notify_admins(db, f"{user.first_name} answered {dispute.code}", dispute.technician_response[:200])
    db.commit()
    db.refresh(dispute)
    return dispute_out(dispute)


@router.post("/disputes/{dispute_id}/withdraw", response_model=s.DisputeOut)
def withdraw(dispute_id: str, user: CurrentUser, db: DB):
    dispute = _load(db, dispute_id)
    if dispute.customer_id != user.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Dispute not found")
    lock_request(db, dispute.request_id)
    db.refresh(dispute, ["status"])
    if dispute.status != DisputeStatus.OPEN:
        raise HTTPException(status.HTTP_409_CONFLICT, "This dispute is closed")
    req = dispute.request
    dispute.status = DisputeStatus.WITHDRAWN
    dispute.resolved_at = utcnow()
    db.add(RequestUpdate(request_id=req.id, author_id=user.id, text="You withdrew your problem report."))
    notify(
        db,
        req.technician.user_id,
        NotificationKind.REQUEST,
        f"{user.first_name} withdrew the report on {req.code}",
        f"{req.device} · {req.service_name}",
        "/technician/dashboard?section=jobs",
    )
    db.commit()
    db.refresh(dispute)
    return dispute_out(dispute)


@router.post("/admin/disputes/{dispute_id}/resolve", response_model=s.DisputeOut)
def resolve(dispute_id: str, data: s.DisputeResolveIn, admin: AdminUser, db: DB):
    dispute = _load(db, dispute_id)
    lock_request(db, dispute.request_id)  # two decisions, or a decision and a withdrawal, can't cross
    db.refresh(dispute, ["status"])
    if dispute.status != DisputeStatus.OPEN:
        raise HTTPException(status.HTTP_409_CONFLICT, "This dispute is already closed")
    req = dispute.request
    dispute.status = DisputeStatus.RESOLVED
    dispute.outcome = data.outcome
    dispute.resolution_note = data.note.strip()
    dispute.resolved_by_id = admin.id
    dispute.resolved_at = utcnow()
    decision = OUTCOME_TEXT[data.outcome]
    if data.outcome == DisputeOutcome.REFUND:
        mark_refund_due(db, req)
    db.add(RequestUpdate(request_id=req.id, author_id=admin.id, text=f"Koresha resolved {dispute.code}: {decision}"))
    for user_id, link in (
        (req.customer_id, "/customer/dashboard?section=requests"),
        (req.technician.user_id, "/technician/dashboard?section=jobs"),
    ):
        notify(
            db,
            user_id,
            NotificationKind.REQUEST,
            f"Decision on {dispute.code} ({req.code})",
            f"{decision} {dispute.resolution_note}"[:1000],
            link,
            email=True,
        )
    tone = ActivityTone.RED if data.outcome == DisputeOutcome.REFUND else ActivityTone.GREEN
    log_activity(db, "dispute.resolved", "Dispute resolved", f"{dispute.code}: {decision}", tone, admin.id)
    db.commit()
    db.refresh(dispute)
    return dispute_out(dispute)
