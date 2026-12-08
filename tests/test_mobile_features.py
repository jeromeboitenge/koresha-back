"""Push notifications to the mobile app, and deleting an account."""

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from conftest import API, login
from sqlalchemy import select

from app.core.db import SessionLocal
from app.models import PushToken, RepairRequest, User
from app.services import notify_email, push

TOKEN = "ExponentPushToken[test-marcus-phone]"


def booking(name: str = "Real Person") -> dict:
    return {
        "technicianId": "marcus-vance",
        "serviceName": "Full Laptop Diagnostic",
        "device": "Dell Latitude",
        "issue": "Won't charge at all.",
        "serviceMode": "In-shop",
        "contactName": name,
        "contact": "+250788000444",
        "preferredAt": (datetime.now(UTC) + timedelta(days=3)).isoformat(),
    }


@pytest.fixture
def sent(monkeypatch):
    """Run background jobs immediately and capture what would go to Expo."""
    batches: list[list[dict]] = []

    def fake_post(messages):
        batches.append(messages)
        return [
            {"status": "error", "details": {"error": "DeviceNotRegistered"}} if "gone" in m["to"] else {"status": "ok"} for m in messages
        ]

    monkeypatch.setattr(notify_email, "dispatch", lambda job: job())
    monkeypatch.setattr(push, "post_to_expo", fake_post)
    return batches


def test_new_request_is_pushed_to_the_technicians_phone(client, customer, technician, sent):
    r = client.put(f"{API}/users/me/push-token", headers=technician, json={"token": TOKEN, "platform": "ios"})
    assert r.status_code == 200, r.text
    assert client.post(f"{API}/requests", headers=customer, json=booking()).status_code == 201

    messages = [m for batch in sent for m in batch]
    assert any(m["to"] == TOKEN and "request" in m["title"].lower() for m in messages), messages
    assert all(m["data"]["link"] is None or m["data"]["link"].startswith("/") for m in messages)


def test_uninstalled_app_token_is_removed(client, customer, technician, sent):
    gone = "ExponentPushToken[gone-phone]"
    assert client.put(f"{API}/users/me/push-token", headers=technician, json={"token": gone, "platform": "android"}).status_code == 200
    client.post(f"{API}/requests", headers=customer, json=booking())
    with SessionLocal() as db:
        assert db.scalar(select(PushToken).where(PushToken.token == gone)) is None


def test_push_token_moves_to_the_new_account_and_can_be_removed(client, customer, technician):
    client.put(f"{API}/users/me/push-token", headers=technician, json={"token": TOKEN, "platform": "ios"})
    client.put(f"{API}/users/me/push-token", headers=customer, json={"token": TOKEN, "platform": "ios"})
    with SessionLocal() as db:
        owner = db.scalar(select(PushToken.user_id).where(PushToken.token == TOKEN))
        assert db.get(User, owner).email == "jordan.ellis@demo.koresha"
    assert client.delete(f"{API}/users/me/push-token", headers=customer, params={"token": TOKEN}).status_code == 200
    with SessionLocal() as db:
        assert db.scalar(select(PushToken).where(PushToken.token == TOKEN)) is None


def test_invalid_push_token_is_rejected(client, customer):
    r = client.put(f"{API}/users/me/push-token", headers=customer, json={"token": "not-a-token-at-all", "platform": "ios"})
    assert r.status_code == 422


def test_delete_account(client, admin):
    body = client.post(
        f"{API}/auth/register",
        json={"fullName": "Aline Uwase", "email": "aline@example.com", "password": "Strong#Pass2026", "phone": "+250788111222"},
    ).json()
    headers = {"Authorization": f"Bearer {body['accessToken']}"}
    assert client.post(f"{API}/auth/email/verify", headers=headers, json={"code": body["devCode"]}).status_code == 200
    request_id = client.post(f"{API}/requests", headers=headers, json=booking("Aline Uwase")).json()["id"]

    wrong = client.post(f"{API}/users/me/delete", headers=headers, json={"password": "nope"})
    assert wrong.status_code == 400
    r = client.post(f"{API}/users/me/delete", headers=headers, json={"password": "Strong#Pass2026"})
    assert r.status_code == 200, r.text

    # Signed out everywhere and can't sign back in; the email is free to use again.
    assert client.get(f"{API}/auth/me", headers=headers).status_code == 401
    assert client.post(f"{API}/auth/login", json={"email": "aline@example.com", "password": "Strong#Pass2026"}).status_code == 401
    with SessionLocal() as db:
        user = db.get(User, uuid.UUID(body["user"]["id"]))
        assert user.deleted_at is not None and user.name == "Deleted user"
        assert user.phone is None and "aline" not in user.email
        req = db.get(RepairRequest, uuid.UUID(request_id))
        assert req.status == "cancelled" and req.contact == "" and req.contact_name == "Deleted user"
    # The technician was told; admins no longer see the account.
    tech = login(client, "marcus.vance@demo.koresha")
    titles = [n["title"] for n in client.get(f"{API}/notifications", headers=tech).json()]
    assert any("was cancelled" in t for t in titles)
    emails = [u["email"] for u in client.get(f"{API}/admin/users", headers=admin, params={"limit": 200}).json()["items"]]
    assert not any(e.endswith("@deleted.koresha") for e in emails)
    assert (
        client.post(
            f"{API}/auth/register", json={"fullName": "Aline Uwase", "email": "aline@example.com", "password": "Strong#Pass2026"}
        ).status_code
        == 201
    )


def test_admin_cannot_delete_from_the_app(client, admin):
    r = client.post(f"{API}/users/me/delete", headers=admin, json={"password": "Koresha#2026"})
    assert r.status_code == 400
