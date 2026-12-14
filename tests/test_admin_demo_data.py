"""Administrators can see and remove all sample (@demo.koresha) data from the dashboard in one step."""

import pytest
from conftest import API, CUSTOMER, login
from sqlalchemy import func, select

from app.core.db import SessionLocal
from app.core.enums import UserRole
from app.models import ActivityEvent, TechnicianProfile, User

EMAIL, PASSWORD = "owner.admin@example.com", "Owner#Pass2026"


@pytest.fixture(scope="module")
def owner_account(seeded_db):
    """A verified administrator who is not one of the demo accounts (registered once per module)."""
    from fastapi.testclient import TestClient

    from app.main import app

    client = TestClient(app, headers={"X-Koresha-Client": "web"})
    body = client.post(f"{API}/auth/register", json={"fullName": "Site Owner", "email": EMAIL, "password": PASSWORD}).json()
    headers = {"Authorization": f"Bearer {body['accessToken']}"}
    assert client.post(f"{API}/auth/email/verify", headers=headers, json={"code": body["devCode"]}).status_code == 200
    with SessionLocal() as db:
        db.execute(User.__table__.update().where(User.email == EMAIL).values(role=UserRole.ADMIN))
        db.commit()


@pytest.fixture
def real_admin(client, owner_account) -> dict:
    return login(client, EMAIL, PASSWORD)


def demo_users(db) -> int:
    return db.scalar(select(func.count()).select_from(User).where(User.email.like("%@demo.koresha"))) or 0


def test_only_admins_can_see_demo_data(client, customer):
    assert client.get(f"{API}/admin/demo-data", headers=customer).status_code == 403
    assert client.post(f"{API}/admin/demo-data/delete", headers=customer, json={"confirm": "DELETE"}).status_code == 403


def test_demo_admin_sees_counts_but_cannot_delete(client, admin):
    r = client.get(f"{API}/admin/demo-data", headers=admin)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["accounts"] > 0
    labels = {item["label"] for item in body["items"]}
    assert {"accounts", "technician profiles", "repair requests"} <= labels
    assert all(item["count"] > 0 for item in body["items"])

    r = client.post(f"{API}/admin/demo-data/delete", headers=admin, json={"confirm": "DELETE"})
    assert r.status_code == 409
    with SessionLocal() as db:
        assert demo_users(db) == body["accounts"]


def test_delete_requires_typed_confirmation(client, real_admin):
    headers = real_admin
    for payload in ({}, {"confirm": "delete"}, {"confirm": "yes"}):
        assert client.post(f"{API}/admin/demo-data/delete", headers=headers, json=payload).status_code == 422
    with SessionLocal() as db:
        assert demo_users(db) > 0


def test_real_admin_removes_all_demo_data_at_once(client, real_admin):
    headers = real_admin
    before = client.get(f"{API}/admin/demo-data", headers=headers).json()

    r = client.post(f"{API}/admin/demo-data/delete", headers=headers, json={"confirm": "DELETE"})
    assert r.status_code == 200, r.text
    assert r.json()["accounts"] == before["accounts"]

    with SessionLocal() as db:
        assert demo_users(db) == 0
        assert db.scalar(select(func.count()).select_from(TechnicianProfile)) == 0
        event = db.scalar(select(ActivityEvent).where(ActivityEvent.action == "demo.deleted"))
        assert event is not None and "Site Owner" in event.detail
        assert db.scalar(select(User).where(User.email == EMAIL)) is not None

    # Demo sign-ins stop working, the public marketplace is empty, and a second run is a no-op.
    r = client.post(f"{API}/auth/login", json={"email": CUSTOMER, "password": "Koresha#2026"})
    assert r.status_code == 401
    assert client.get(f"{API}/technicians").json()["total"] == 0
    after = client.get(f"{API}/admin/demo-data", headers=headers).json()
    assert after == {"accounts": 0, "items": [], "realTechniciansAffected": 0}
    r = client.post(f"{API}/admin/demo-data/delete", headers=headers, json={"confirm": "DELETE"})
    assert r.status_code == 200 and r.json()["accounts"] == 0
