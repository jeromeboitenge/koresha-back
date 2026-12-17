import uuid
from datetime import timedelta

from conftest import API, login
from sqlalchemy import update
from test_workflows import _new_request

from app.core.db import SessionLocal
from app.core.security import utcnow
from app.models import RepairRequest

EARNINGS = f"{API}/technician/me/earnings"
PROBLEM = {"reason": "not_fixed", "description": "The screen still flickers after the repair."}


def _completed(client, customer, technician) -> dict:
    rid = _new_request(client, customer).json()["id"]
    for step in ("accepted", "in_progress", "completed"):
        r = client.post(f"{API}/requests/{rid}/status", headers=technician, json={"status": step})
        assert r.status_code == 200, r.text
    return r.json()


def test_dispute_holds_the_money_until_an_administrator_decides(client, customer, technician, admin):
    job = _completed(client, customer, technician)
    rid = job["id"]
    assert client.get(f"{API}/requests/{rid}", headers=customer).json()["canDispute"] is True
    assert client.get(f"{API}/requests/{rid}", headers=technician).json()["canDispute"] is False

    # Only the customer of the repair can report a problem.
    assert client.post(f"{API}/requests/{rid}/dispute", headers=technician, json=PROBLEM).status_code == 403
    outsider = login(client, "maya.lin@demo.koresha")
    assert client.post(f"{API}/requests/{rid}/dispute", headers=outsider, json=PROBLEM).status_code == 404

    r = client.post(f"{API}/requests/{rid}/dispute", headers=customer, json=PROBLEM)
    assert r.status_code == 201, r.text
    dispute = r.json()
    assert dispute["code"].startswith("DSP-") and dispute["status"] == "open" and dispute["requestCode"] == job["code"]
    assert client.post(f"{API}/requests/{rid}/dispute", headers=customer, json=PROBLEM).status_code == 409  # one at a time
    assert client.get(f"{API}/requests/{rid}", headers=customer).json()["dispute"]["id"] == dispute["id"]

    # The repair can't be confirmed while disputed, so the amount stays out of the balance.
    held = client.get(EARNINGS, headers=technician).json()["availableBalance"]
    assert client.post(f"{API}/requests/{rid}/confirm", headers=customer).status_code == 409

    # The technician answers; the administrator sees it and decides.
    r = client.post(f"{API}/disputes/{dispute['id']}/respond", headers=technician, json={"text": "Bring it back, I'll check it."})
    assert r.json()["technicianResponse"] == "Bring it back, I'll check it."
    assert any(d["id"] == dispute["id"] for d in client.get(f"{API}/disputes", headers=admin, params={"status": "open"}).json())
    assert (
        client.post(
            f"{API}/admin/disputes/{dispute['id']}/resolve", headers=customer, json={"outcome": "redo", "note": "x" * 5}
        ).status_code
        == 403
    )
    r = client.post(f"{API}/admin/disputes/{dispute['id']}/resolve", headers=admin, json={"outcome": "redo", "note": "Repair it again."})
    assert r.status_code == 200 and r.json()["status"] == "resolved" and r.json()["outcome"] == "redo"
    assert (
        client.post(f"{API}/admin/disputes/{dispute['id']}/resolve", headers=admin, json={"outcome": "redo", "note": "Again."}).status_code
        == 409
    )
    assert any("Decision on" in n["title"] for n in client.get(f"{API}/notifications", headers=customer).json())

    # Once decided, the customer can confirm and the amount reaches the balance.
    assert client.post(f"{API}/requests/{rid}/confirm", headers=customer).status_code == 200
    assert client.get(EARNINGS, headers=technician).json()["availableBalance"] > held


def test_refund_removes_the_job_from_earnings(client, customer, technician, admin):
    job = _completed(client, customer, technician)
    lifetime = client.get(EARNINGS, headers=technician).json()["lifetimeEarnings"]
    dispute = client.post(f"{API}/requests/{job['id']}/dispute", headers=customer, json=PROBLEM).json()
    client.post(f"{API}/admin/disputes/{dispute['id']}/resolve", headers=admin, json={"outcome": "refund", "note": "Refunded in full."})
    assert client.get(EARNINGS, headers=technician).json()["lifetimeEarnings"] < lifetime
    req = client.get(f"{API}/requests/{job['id']}", headers=customer).json()
    assert req["canDispute"] is False  # refunded: nothing left to claim


def test_withdraw_and_warranty_window(client, customer, technician):
    job = _completed(client, customer, technician)
    rid = job["id"]
    dispute = client.post(f"{API}/requests/{rid}/dispute", headers=customer, json=PROBLEM).json()
    assert client.post(f"{API}/disputes/{dispute['id']}/withdraw", headers=technician).status_code == 404
    r = client.post(f"{API}/disputes/{dispute['id']}/withdraw", headers=customer)
    assert r.json()["status"] == "withdrawn"
    assert client.post(f"{API}/requests/{rid}/confirm", headers=customer).status_code == 200

    # Confirmed, but still under warranty: a warranty claim is possible.
    assert client.get(f"{API}/requests/{rid}", headers=customer).json()["canDispute"] is True
    claim = {"reason": "came_back", "description": "It stopped charging again after a week."}
    r = client.post(f"{API}/requests/{rid}/dispute", headers=customer, json=claim)
    assert r.status_code == 201
    client.post(f"{API}/disputes/{r.json()['id']}/withdraw", headers=customer)

    # After the warranty, no more claims.
    with SessionLocal() as db:
        db.execute(update(RepairRequest).where(RepairRequest.id == uuid.UUID(rid)).values(completed_at=utcnow() - timedelta(days=400)))
        db.commit()
    assert client.get(f"{API}/requests/{rid}", headers=customer).json()["canDispute"] is False
    assert client.post(f"{API}/requests/{rid}/dispute", headers=customer, json=claim).status_code == 409


def test_open_requests_cannot_be_disputed(client, customer):
    rid = _new_request(client, customer).json()["id"]
    assert client.post(f"{API}/requests/{rid}/dispute", headers=customer, json=PROBLEM).status_code == 409
    assert (
        client.post(f"{API}/requests/{rid}/dispute", headers=customer, json={"reason": "bad", "description": "x" * 20}).status_code == 422
    )
