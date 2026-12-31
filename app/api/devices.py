"""Saved devices: every repair, receipt and warranty of a device in one place."""

from fastapi import APIRouter, HTTPException, status
from sqlalchemy import or_, select

from app import schemas as s
from app.core.deps import DB, CustomerUser, VerifiedCustomer, parse_uuid
from app.core.enums import RequestStatus
from app.core.security import aware, utcnow
from app.models import Device, RepairRequest, User
from app.services.accounts import check_categories
from app.services.businesses import OWNER, can_use_device, membership
from app.services.core import dollars

router = APIRouter(prefix="/devices", tags=["devices"])

MAX_DEVICES = 200


def _history(db: DB, devices: list[Device]) -> dict:
    ids = [d.id for d in devices]
    rows: dict = {d.id: [] for d in devices}
    if ids:
        stmt = select(RepairRequest).where(RepairRequest.device_id.in_(ids)).order_by(RepairRequest.created_at.desc())
        for r in db.scalars(stmt).unique():
            rows[r.device_id].append(r)
    return rows


def _fields(device: Device, repairs: list[RepairRequest], user: User) -> dict:
    done = [r for r in repairs if r.status == RequestStatus.COMPLETED]
    active = [aware(u) for r in done if (u := r.warranty_until) is not None and aware(u) > utcnow()]
    return dict(
        id=str(device.id),
        name=device.name,
        category=device.category_slug,
        serial=device.serial,
        notes=device.notes,
        for_business=device.organization_id is not None,
        mine=device.owner_id == user.id,
        repairs=len(done),
        spent=dollars(sum(r.estimate_cents for r in done)),
        last_repair_at=max((aware(r.completed_at) for r in done if r.completed_at), default=None),
        warranty_until=max(active, default=None),
        created_at=device.created_at,
    )


def _detail(db: DB, device: Device, user: User) -> s.DeviceDetailOut:
    repairs = _history(db, [device])[device.id]
    return s.DeviceDetailOut(
        **_fields(device, repairs, user),
        history=[
            s.DeviceRepairOut(
                request_id=str(r.id),
                code=r.code,
                service=r.service_name,
                technician_name=r.technician.user.name,
                technician_id=r.technician.slug,
                status=r.status,
                amount=dollars(r.estimate_cents),
                created_at=r.created_at,
                completed_at=r.completed_at,
                warranty_until=r.warranty_until,
                mine=r.customer_id == user.id,
            )
            for r in repairs
        ],
    )


def _load(db: DB, device_id: str, user: User, *, change: bool = False) -> Device:
    device = db.get(Device, parse_uuid(device_id, "Device"))
    if device is None or not can_use_device(db, device, user):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Device not found")
    if change and device.owner_id != user.id:
        member = membership(db, user)
        if member is None or member.role != OWNER:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Only the person who added it or the business owner can change this device")
    return device


@router.get("", response_model=list[s.DeviceOut])
def my_devices(user: CustomerUser, db: DB):
    member = membership(db, user)
    mine = Device.owner_id == user.id
    where = or_(mine, Device.organization_id == member.organization_id) if member else mine
    devices = list(db.scalars(select(Device).where(where).order_by(Device.created_at.desc()).limit(MAX_DEVICES * 2)))
    history = _history(db, devices)
    return [s.DeviceOut(**_fields(d, history[d.id], user)) for d in devices]


@router.post("", response_model=s.DeviceDetailOut, status_code=status.HTTP_201_CREATED)
def add_device(data: s.DeviceIn, user: VerifiedCustomer, db: DB):
    if data.category:
        check_categories(db, [data.category])
    if len(db.scalars(select(Device.id).where(Device.owner_id == user.id)).all()) >= MAX_DEVICES:
        raise HTTPException(status.HTTP_409_CONFLICT, f"You can save up to {MAX_DEVICES} devices")
    member = membership(db, user)
    if data.for_business and member is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "You are not part of a business account")
    request = None
    if data.request_id:
        request = db.get(RepairRequest, parse_uuid(data.request_id, "Request"))
        if request is None or request.customer_id != user.id:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Request not found")
        if request.device_id is not None:
            raise HTTPException(status.HTTP_409_CONFLICT, "This repair already belongs to a saved device")
    device = Device(
        owner_id=user.id,
        organization_id=member.organization_id if data.for_business and member else None,
        name=data.name,
        category_slug=data.category or (request.category_slug if request else None),
        serial=data.serial.strip(),
        notes=data.notes.strip(),
    )
    db.add(device)
    db.flush()
    if request is not None:
        request.device_id = device.id
    db.commit()
    db.refresh(device)
    return _detail(db, device, user)


@router.get("/{device_id}", response_model=s.DeviceDetailOut)
def get_device(device_id: str, user: CustomerUser, db: DB):
    return _detail(db, _load(db, device_id, user), user)


@router.patch("/{device_id}", response_model=s.DeviceDetailOut)
def update_device(device_id: str, data: s.DeviceUpdateIn, user: VerifiedCustomer, db: DB):
    device = _load(db, device_id, user, change=True)
    fields = data.model_dump(exclude_unset=True)
    if fields.get("category"):
        check_categories(db, [fields["category"]])
    if fields.get("name"):
        device.name = fields["name"]
    if "category" in fields:
        device.category_slug = fields["category"] or None
    for key in ("serial", "notes"):
        if fields.get(key) is not None:
            setattr(device, key, fields[key].strip())
    db.commit()
    db.refresh(device)
    return _detail(db, device, user)


@router.delete("/{device_id}", response_model=s.Ok)
def delete_device(device_id: str, user: VerifiedCustomer, db: DB):
    """Forget the device. Its past repairs stay in the customer's requests."""
    device = _load(db, device_id, user, change=True)
    for repair in _history(db, [device])[device.id]:
        repair.device_id = None
    db.delete(device)
    db.commit()
    return s.Ok(message="Device removed")
