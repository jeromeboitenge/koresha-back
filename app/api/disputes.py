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
from app.services import handover
from app.services.core import can_open_dispute, dispute_out, latest_dispute, log_activity, notify, notify_admins, with_unique_number
from app.services.settlement import lock_request, mark_refund_due

router = APIRouter(tags=["disputes"])

REASON_TEXT = {
    DisputeReason.NOT_FIXED: "the problem isn't fixed",
    DisputeReason.CAME_BACK: "the problem came back",
    DisputeReason.DAMAGED: "something else was damaged",
    DisputeReason.OVERCHARGED: "the price wasn't what was agreed",
    DisputeReason.OTHER: "another problem",
}
# Problems a second repair can put right. Damage and money need an administrator.
REPAIRABLE = (DisputeReason.NOT_FIXED, DisputeReason.CAME_BACK)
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


def _notify_admins(db: DB, title: str, detail: str) -> None:
    notify_admins(db, NotificationKind.SYSTEM, title, detail, "/admin/dashboard?section=disputes")


@router.post("/requests/{request_id}/dispute", response_model=s.DisputeOut, status_code=status.HTTP_201_CREATED)
@limiter.limit("10/day")
def open_dispute(request: Request, request_id: str, data: s.DisputeIn, user: VerifiedCustomer, db: DB):
    req = load_request(db, request_id, user, lock=True)
    if req.customer_id != user.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Request not found")
    if not can_open_dispute(req, latest_dispute(db, req)):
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


@router.post("/disputes/{dispute_id}/accept", response_model=s.DisputeOut)
def accept_claim(dispute_id: str, user: CurrentUser, db: DB):
    """The technician agrees to repair it again for free, so nobody waits for an administrator."""
    dispute = _load(db, dispute_id)
    req = dispute.request
    if req.technician.user_id != user.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Dispute not found")
    lock_request(db, dispute.request_id)
    db.refresh(dispute, ["status"])
    if dispute.status != DisputeStatus.OPEN:
        raise HTTPException(status.HTTP_409_CONFLICT, "This dispute is closed")
    if dispute.reason not in REPAIRABLE:
        raise HTTPException(status.HTTP_409_CONFLICT, "Koresha has to decide this kind of problem. Send your answer instead.")
    now = utcnow()
    dispute.status = DisputeStatus.RESOLVED
    dispute.outcome = DisputeOutcome.REDO
    dispute.accepted_by_technician = True
    dispute.technician_responded_at = dispute.technician_responded_at or now
    dispute.resolved_at = now
    dispute.escalated_at = None  # the repair has its own deadline
    dispute.resolution_note = f"{user.first_name} agreed to repair it again at no cost."
    _start_redo(req)
    db.add(RequestUpdate(request_id=req.id, author_id=user.id, text=f"{user.first_name} will repair it again at no cost."))
    notify(
        db,
        req.customer_id,
        NotificationKind.REQUEST,
        f"{user.first_name} will repair your {req.device} again for free",
        "Arrange when to hand it over. Koresha steps in if it isn't finished in time.",
        "/customer/dashboard?section=requests",
        email=True,
    )
    log_activity(db, "dispute.accepted", "Free repair agreed", f"{dispute.code} on {req.code}.", ActivityTone.GREEN, user.id)
    db.commit()
    db.refresh(dispute)
    return dispute_out(dispute)


def _start_redo(req: RepairRequest) -> None:
    """The device changes hands again: ask for fresh handover codes (the earlier dates stay in the updates)."""
    req.received_at = req.returned_at = None
    handover.new_code(req)


@router.post("/disputes/{dispute_id}/redone", response_model=s.DisputeOut)
def finish_redo(dispute_id: str, user: CurrentUser, db: DB):
    """The technician finished the free second repair. The customer can report again if it still fails."""
    dispute = _load(db, dispute_id)
    req = dispute.request
    if req.technician.user_id != user.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Dispute not found")
    lock_request(db, dispute.request_id)
    db.refresh(dispute, ["redone_at"])
    if dispute.outcome != DisputeOutcome.REDO or dispute.redone_at is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, "There is no free repair to finish here")
    dispute.redone_at = utcnow()
    db.add(RequestUpdate(request_id=req.id, author_id=user.id, text=f"{user.first_name} finished the free repair."))
    notify(
        db,
        req.customer_id,
        NotificationKind.REQUEST,
        f"Your {req.device} was repaired again",
        "Check it. If the problem is still there, report it from your requests.",
        "/customer/dashboard?section=requests",
        email=True,
    )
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
    dispute.escalated_at = None  # a free repair has its own deadline
    if data.outcome == DisputeOutcome.REFUND:
        mark_refund_due(db, req)
    elif data.outcome == DisputeOutcome.REDO:
        _start_redo(req)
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
