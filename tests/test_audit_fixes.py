"""Regression tests for the December 2026 audit: email ownership, payouts, confirmation, rate-limit keys."""

import uuid
from datetime import timedelta

import pytest
from conftest import API, CUSTOMER, TECHNICIAN
from fastapi.testclient import TestClient
from sqlalchemy import select
from starlette.requests import Request

from app.core import config, ratelimit
from app.core.db import SessionLocal
from app.core.enums import RequestStatus
from app.core.security import utcnow
from app.models import RepairRequest, User


@pytest.fixture
def settings(monkeypatch):
    """Override settings for one test: settings(main_admin_email=..., ...)."""

    def apply(**values):
        for key, value in values.items():
            monkeypatch.setenv(key.upper(), str(value))
        config.get_settings.cache_clear()
        return config.get_settings()

    yield apply
    monkeypatch.undo()
    config.get_settings.cache_clear()


def register(client: TestClient, email: str) -> dict:
    r = client.post(f"{API}/auth/register", json={"fullName": "Audit Person", "email": email, "password": "Audit#Pass2026"})
    assert r.status_code == 201, r.text
    body = r.json()
    headers = {"Authorization": f"Bearer {body['accessToken']}"}
    assert client.post(f"{API}/auth/email/verify", headers=headers, json={"code": body["devCode"]}).status_code == 200
    return headers


# ------------------------------------------------------------------ email ownership


def test_changing_email_requires_verifying_the_new_address(client, settings):
    owner = "owner.audit@example.com"
    settings(main_admin_email=owner)
    headers = register(client, "claims.owner@example.com")

    r = client.patch(f"{API}/users/me", headers=headers, json={"email": owner, "currentPassword": "Audit#Pass2026"})
    assert r.status_code == 200, r.text
    assert r.json()["emailVerified"] is False

    # Signing in with the unproven address must not make the account an administrator.
    r = client.post(f"{API}/auth/login", json={"email": owner, "password": "Audit#Pass2026"})
    assert r.status_code == 200
    assert r.json()["user"]["role"] == "customer"


def test_unverified_after_email_change_cannot_take_actions(client):
    headers = register(client, "changes.email@example.com")
    client.patch(f"{API}/users/me", headers=headers, json={"email": "changed.email@example.com", "currentPassword": "Audit#Pass2026"})
    r = client.post(f"{API}/conversations", headers=headers, json={"technicianId": "marcus-vance"})
    assert r.status_code == 403


# ------------------------------------------------------------------ technician profile


def test_null_for_a_required_profile_field_is_a_validation_error(client, technician):
    r = client.patch(f"{API}/technician/me", headers=technician, json={"title": None})
    assert r.status_code == 422
    assert "title" in r.json()["error"]["message"]


def test_business_name_can_be_cleared(client, technician):
    assert client.patch(f"{API}/technician/me", headers=technician, json={"businessName": None}).status_code == 200


def test_unknown_categories_are_rejected(client, technician):
    r = client.patch(f"{API}/technician/me", headers=technician, json={"categories": ["time-machines"]})
    assert r.status_code == 422
    r = client.post(
        f"{API}/technician/me/services", headers=technician, json={"name": "X", "price": 1000, "duration": "1h", "category": "nope"}
    )
    assert r.status_code == 422


# ------------------------------------------------------------- confirmation & payouts


def _completed_request(client: TestClient, customer: dict, technician: dict, estimate: float) -> str:
    r = client.post(
        f"{API}/requests",
        headers=customer,
        json={
            "technicianId": "marcus-vance",
            "serviceName": "Screen replacement",
            "device": "Audit phone",
            "issue": "The screen is cracked across the middle.",
            "serviceMode": "In-shop",
            "contactName": "Jordan",
            "contact": "+250788000000",
        },
    )
    assert r.status_code == 201, r.text
    request_id = r.json()["id"]
    for status, extra in (("accepted", {"estimate": estimate}), ("in_progress", {}), ("completed", {})):
        r = client.post(f"{API}/requests/{request_id}/status", headers=technician, json={"status": status, **extra})
        assert r.status_code == 200, r.text
    return request_id


def test_completed_jobs_reach_the_balance_only_once_confirmed(client, customer, technician):
    before = client.get(f"{API}/technician/me/earnings", headers=technician).json()
    request_id = _completed_request(client, customer, technician, estimate=50_000)

    pending = client.get(f"{API}/technician/me/earnings", headers=technician).json()
    assert pending["availableBalance"] == before["availableBalance"]
    assert pending["awaitingConfirmation"] == before["awaitingConfirmation"] + 45_000  # minus the 10% fee

    # Only the customer who asked for the repair can confirm it.
    assert client.post(f"{API}/requests/{request_id}/confirm", headers=technician).status_code == 403
    r = client.post(f"{API}/requests/{request_id}/confirm", headers=customer)
    assert r.status_code == 200 and r.json()["confirmedAt"] is not None

    after = client.get(f"{API}/technician/me/earnings", headers=technician).json()
    assert after["availableBalance"] == before["availableBalance"] + 45_000
    assert after["awaitingConfirmation"] == before["awaitingConfirmation"]


def test_unconfirmed_jobs_settle_automatically(client, customer, technician):
    before = client.get(f"{API}/technician/me/earnings", headers=technician).json()
    request_id = _completed_request(client, customer, technician, estimate=10_000)
    with SessionLocal() as db:
        req = db.get(RepairRequest, uuid.UUID(request_id))
        req.completed_at = utcnow() - timedelta(days=4)
        db.commit()
    after = client.get(f"{API}/technician/me/earnings", headers=technician).json()
    assert after["availableBalance"] == before["availableBalance"] + 9_000


def test_confirm_needs_a_completed_repair(client, customer):
    with SessionLocal() as db:
        customer_id = db.scalar(select(User.id).where(User.email == CUSTOMER))
        pending = db.scalar(
            select(RepairRequest.id).where(RepairRequest.customer_id == customer_id, RepairRequest.status == RequestStatus.PENDING)
        )
    assert pending is not None
    assert client.post(f"{API}/requests/{pending}/confirm", headers=customer).status_code == 409


def test_payout_method_withdrawal_and_admin_settlement(client, technician, admin):
    r = client.put(f"{API}/technician/me/payout-method", headers=technician, json={"label": "MTN MoMo · 0788 123 456"})
    assert r.status_code == 200 and r.json()["payoutMethod"] == "MTN MoMo · 0788 123 456"

    balance = client.get(f"{API}/technician/me/earnings", headers=technician).json()["availableBalance"]
    assert balance >= 2000
    r = client.post(f"{API}/technician/me/payouts", headers=technician, json={"amount": 1000})
    assert r.status_code == 201, r.text
    assert r.json()["availableBalance"] == balance - 1000

    queue = client.get(f"{API}/admin/payouts", headers=admin).json()
    payout = next(p for p in queue if p["technicianSlug"] == "marcus-vance" and p["amount"] == 1000)

    # Marking paid needs the transfer reference; rejecting gives the money back.
    assert client.post(f"{API}/admin/payouts/{payout['id']}", headers=admin, json={"action": "paid"}).status_code == 422
    r = client.post(f"{API}/admin/payouts/{payout['id']}", headers=admin, json={"action": "reject", "reference": "Wrong number"})
    assert r.status_code == 200 and r.json()["status"] == "rejected"
    assert client.get(f"{API}/technician/me/earnings", headers=technician).json()["availableBalance"] == balance
    assert client.post(f"{API}/admin/payouts/{payout['id']}", headers=admin, json={"action": "paid", "reference": "X"}).status_code == 409

    r = client.post(f"{API}/technician/me/payouts", headers=technician, json={"amount": 1000})
    second = next(p for p in client.get(f"{API}/admin/payouts", headers=admin).json() if p["technicianSlug"] == "marcus-vance")
    r = client.post(f"{API}/admin/payouts/{second['id']}", headers=admin, json={"action": "paid", "reference": "MP-1234"})
    assert r.status_code == 200 and r.json()["status"] == "paid" and r.json()["reference"] == "MP-1234"


def test_payout_admin_endpoints_need_an_administrator(client, technician):
    assert client.get(f"{API}/admin/payouts", headers=technician).status_code == 403


# ------------------------------------------------------------------- demo accounts


def test_demo_accounts_cannot_sign_in_in_production(client, settings):
    prod = dict(app_env="production", secret_key="x" * 40, cookie_secure=True, allow_dev_tokens=False)
    settings(**prod)
    r = client.post(f"{API}/auth/login", json={"email": TECHNICIAN, "password": "Koresha#2026"})
    assert r.status_code == 403
    settings(**prod, allow_demo_logins=True)
    assert client.post(f"{API}/auth/login", json={"email": TECHNICIAN, "password": "Koresha#2026"}).status_code == 200


# ------------------------------------------------------------------ rate-limit keys


def _request(headers: dict[str, str], host: str = "10.0.0.1") -> Request:
    raw = [(k.lower().encode(), v.encode()) for k, v in headers.items()]
    return Request({"type": "http", "headers": raw, "client": (host, 1234)})


def test_client_ip_ignores_forged_forwarded_for(settings):
    settings(proxy_secret="s3cret-value")
    # A caller can put anything at the front of X-Forwarded-For; the load balancer appends the real address.
    assert ratelimit.client_ip(_request({"X-Forwarded-For": "1.2.3.4, 203.0.113.9"})) == "203.0.113.9"
    # The client-IP header counts only with the proxy's secret.
    assert ratelimit.client_ip(_request({"X-Koresha-Client-IP": "1.2.3.4"})) == "10.0.0.1"
    trusted = {"X-Koresha-Client-IP": "198.51.100.7", "X-Koresha-Proxy-Secret": "s3cret-value", "X-Forwarded-For": "76.76.21.21"}
    assert ratelimit.client_ip(_request(trusted)) == "198.51.100.7"
    assert ratelimit.client_ip(_request({**trusted, "X-Koresha-Proxy-Secret": "wrong"})) == "76.76.21.21"


# -------------------------------------------------------------------- notifications


def test_message_notifications_are_grouped_per_conversation(client, customer, technician):
    conv = client.post(f"{API}/conversations", headers=customer, json={"technicianId": "marcus-vance"}).json()
    for text in ("First question", "Second question"):
        assert client.post(f"{API}/conversations/{conv['id']}/messages", headers=customer, json={"body": text}).status_code == 201
    links = [n["link"] for n in client.get(f"{API}/notifications", headers=technician).json() if n["kind"] == "message"]
    assert links.count(f"/technician/dashboard?section=messages&conversation={conv['id']}") == 1
