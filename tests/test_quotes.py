from datetime import datetime, timedelta

from conftest import API, TECHNICIAN, login
from test_workflows import _new_request


def _accepted_request(client, customer, technician) -> str:
    rid = _new_request(client, customer).json()["id"]
    assert client.post(f"{API}/requests/{rid}/status", headers=technician, json={"status": "accepted"}).status_code == 200
    return rid


def test_quote_accepted_becomes_the_price(client, customer, technician):
    rid = _accepted_request(client, customer, technician)

    assert client.post(f"{API}/requests/{rid}/quote", headers=customer, json={"amount": 10_000}).status_code == 403
    assert client.post(f"{API}/requests/{rid}/quote", headers=technician, json={"amount": 0}).status_code == 422
    assert client.post(f"{API}/requests/{rid}/quote/respond", headers=customer, json={"accept": True}).status_code == 409

    r = client.post(f"{API}/requests/{rid}/quote", headers=technician, json={"amount": 45_000, "note": "New charging port."})
    assert r.status_code == 200, r.text
    quote = r.json()["quote"]
    assert quote["amount"] == 45_000 and quote["status"] == "pending" and quote["note"] == "New charging port."
    assert r.json()["estimate"] != 45_000  # not the price until the customer agrees

    notes = client.get(f"{API}/notifications", headers=customer).json()
    assert any("RWF 45,000" in n["title"] for n in notes)

    r = client.post(f"{API}/requests/{rid}/quote/respond", headers=customer, json={"accept": True})
    assert r.status_code == 200
    assert r.json()["quote"]["status"] == "accepted" and r.json()["estimate"] == 45_000
    # Answered once only.
    assert client.post(f"{API}/requests/{rid}/quote/respond", headers=customer, json={"accept": False}).status_code == 409


def test_declined_quote_keeps_the_price_and_a_new_quote_can_follow(client, customer, technician):
    rid = _accepted_request(client, customer, technician)
    price = client.get(f"{API}/requests/{rid}", headers=customer).json()["estimate"]

    client.post(f"{API}/requests/{rid}/quote", headers=technician, json={"amount": 90_000})
    r = client.post(f"{API}/requests/{rid}/quote/respond", headers=customer, json={"accept": False})
    assert r.json()["quote"]["status"] == "declined" and r.json()["estimate"] == price

    r = client.post(f"{API}/requests/{rid}/quote", headers=technician, json={"amount": 70_000})
    assert r.json()["quote"]["status"] == "pending" and r.json()["quote"]["respondedAt"] is None


def test_unanswered_quote_expires_when_the_job_ends(client, customer, technician):
    rid = _accepted_request(client, customer, technician)
    client.post(f"{API}/requests/{rid}/quote", headers=technician, json={"amount": 30_000})
    r = client.post(f"{API}/requests/{rid}/status", headers=technician, json={"status": "cancelled"})
    assert r.json()["quote"]["status"] == "expired"
    assert client.post(f"{API}/requests/{rid}/quote", headers=technician, json={"amount": 30_000}).status_code == 409
    assert client.post(f"{API}/requests/{rid}/quote/respond", headers=customer, json={"accept": True}).status_code == 409


def test_receipt_after_completion(client, customer, technician, admin):
    rid = _accepted_request(client, customer, technician)
    assert client.get(f"{API}/requests/{rid}/receipt", headers=customer).status_code == 409

    client.post(f"{API}/requests/{rid}/status", headers=technician, json={"status": "in_progress"})
    r = client.post(f"{API}/requests/{rid}/status", headers=technician, json={"status": "completed"})
    assert r.status_code == 200, r.text
    job = r.json()
    warranty_days = client.get(f"{API}/technicians/marcus-vance").json()["warrantyDays"]
    assert job["warrantyUntil"] is not None

    receipt = client.get(f"{API}/requests/{rid}/receipt", headers=customer).json()
    number = job["code"].removeprefix("REQ-")
    assert receipt["number"] == f"RCT-{number}" and receipt["requestCode"] == job["code"]
    assert receipt["currency"] == "RWF" and receipt["amount"] == job["estimate"]
    assert receipt["warrantyDays"] == warranty_days
    until = datetime.fromisoformat(receipt["warrantyUntil"])
    completed = datetime.fromisoformat(receipt["completedAt"])
    assert until - completed == timedelta(days=warranty_days)

    # The technician and administrators see it too; nobody else does.
    assert client.get(f"{API}/requests/{rid}/receipt", headers=login(client, TECHNICIAN)).status_code == 200
    assert client.get(f"{API}/requests/{rid}/receipt", headers=admin).status_code == 200
    other = login(client, "maya.lin@demo.koresha")
    assert client.get(f"{API}/requests/{rid}/receipt", headers=other).status_code == 404
