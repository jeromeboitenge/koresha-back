"""app.cleanup_demo removes every @demo.koresha account and its data, and nothing else."""

from datetime import UTC, datetime, timedelta

from conftest import API
from sqlalchemy import func, select, text

from app.cleanup_demo import apply_plan, build_plan
from app.core.db import SessionLocal
from app.models import RepairRequest, SavedTechnician, ServiceCategory, User


def register(client, email: str, role: str = "customer") -> dict:
    payload = {"fullName": "Real Person", "email": email, "password": "Strong#Pass2026", "role": role}
    if role == "technician":
        payload |= {"phone": "+250788000333", "city": "Kigali", "specialties": ["audio"], "experienceYears": 3}
    body = client.post(f"{API}/auth/register", json=payload).json()
    headers = {"Authorization": f"Bearer {body['accessToken']}"}
    assert client.post(f"{API}/auth/email/verify", headers=headers, json={"code": body["devCode"]}).status_code == 200
    return headers


def count(db, model, *where) -> int:
    return db.scalar(select(func.count()).select_from(model).where(*where)) or 0


def test_removes_demo_data_and_keeps_real_accounts(client):
    real_customer = register(client, "real.customer@example.com")
    register(client, "real.tech@example.com", role="technician")
    # A real customer who booked and saved demo technicians.
    r = client.post(
        f"{API}/requests",
        headers=real_customer,
        json={
            "technicianId": "marcus-vance",
            "serviceName": "Full Laptop Diagnostic",
            "device": "Dell Latitude",
            "issue": "Won't charge.",
            "serviceMode": "In-shop",
            "contactName": "Real Person",
            "contact": "+250788000444",
            "preferredAt": (datetime.now(UTC) + timedelta(days=3)).isoformat(),
        },
    )
    assert r.status_code == 201, r.text
    assert client.put(f"{API}/saved-technicians/kenji-sato", headers=real_customer).status_code == 200

    with SessionLocal() as db:
        users_before = count(db, User)
        plan = build_plan(db)
        assert plan.counts["accounts"] > 10 and plan.counts["repair requests"] > 100
        assert count(db, User) == users_before  # dry run changes nothing

        apply_plan(db, plan)
        db.commit()

    with SessionLocal() as db:
        assert count(db, User, User.email.like("%@demo.koresha")) == 0
        assert {e for (e,) in db.execute(select(User.email))} == {"real.customer@example.com", "real.tech@example.com"}
        assert count(db, RepairRequest) == 0  # the real customer's request was with a demo technician
        assert count(db, SavedTechnician) == 0
        assert count(db, ServiceCategory) > 0  # the category taxonomy stays
        # No row points at something that no longer exists.
        if db.get_bind().dialect.name == "sqlite":  # PostgreSQL enforces this itself
            assert db.execute(text("PRAGMA foreign_key_check")).fetchall() == []
        # Running it again finds nothing.
        assert build_plan(db).users == []

    # The real accounts still work.
    assert client.post(f"{API}/auth/login", json={"email": "real.customer@example.com", "password": "Strong#Pass2026"}).status_code == 200
