"""Sample technicians fill an empty marketplace honestly: labelled, not bookable on the live site,
left out of the numbers, and removable with the rest of the demo data."""

import pytest
from conftest import API, login
from sqlalchemy import func, select

from app.cleanup_demo import apply_plan, build_plan
from app.core import config
from app.core.db import SessionLocal
from app.core.enums import UserRole, VerificationStatus
from app.core.security import hash_password, utcnow
from app.models import ServiceCategory, TechnicianProfile, TechnicianService, User
from app.services.samples import add_sample_technicians

PASSWORD = "Real#Pass2026"


def make_user(db, email: str, role: UserRole, city: str = "Kigali") -> User:
    first, _, last = email.split("@")[0].replace(".", " ").title().partition(" ")
    user = User(
        email=email,
        password_hash=hash_password(PASSWORD),
        first_name=first,
        last_name=last or "Person",
        role=role,
        city=city,
        email_verified_at=utcnow(),
        preferences={},
    )
    db.add(user)
    db.flush()
    return user


@pytest.fixture(scope="module", autouse=True)
def real_site(seeded_db):
    """Start from a site with only real people: the demo seed removed, one real technician, one admin, one customer."""
    with SessionLocal() as db:
        apply_plan(db, build_plan(db))
        tech_user = make_user(db, "real.tech@example.com", UserRole.TECHNICIAN, "Nyarugenge, Kigali")
        tech = TechnicianProfile(
            user_id=tech_user.id,
            slug="real-tech",
            title="Phone Repair Technician",
            category_slugs=["smartphone-tablet"],
            service_modes=["In-shop"],
            verification_status=VerificationStatus.VERIFIED,
            verified_at=utcnow(),
        )
        db.add(tech)
        db.flush()
        db.add(
            TechnicianService(
                technician_id=tech.id, name="Screen swap", price_cents=5_000_000, duration="1 hour", category_slug="smartphone-tablet"
            )
        )
        make_user(db, "owner@example.com", UserRole.ADMIN)
        make_user(db, "buyer@example.com", UserRole.CUSTOMER)
        db.commit()


@pytest.fixture
def live_site(monkeypatch):
    """Production settings: samples are labelled and can't be booked."""
    for key, value in {
        "APP_ENV": "production",
        "SECRET_KEY": "production-test-secret-key-0123456789-abcdef",
        "COOKIE_SECURE": "true",
        "ALLOW_DEV_TOKENS": "false",
        "ALLOW_DEMO_LOGINS": "false",
    }.items():
        monkeypatch.setenv(key, value)
    config.get_settings.cache_clear()
    yield
    monkeypatch.undo()
    config.get_settings.cache_clear()


def test_admin_adds_samples_once_without_touching_real_data(client):
    with SessionLocal() as db:
        prices_before = dict(db.execute(select(ServiceCategory.slug, ServiceCategory.starting_price_cents)).all())
        real_before = db.scalar(select(TechnicianService.price_cents).where(TechnicianService.name == "Screen swap"))

    admin = login(client, "owner@example.com", PASSWORD)
    assert client.post(f"{API}/admin/demo-data/samples", headers=login(client, "buyer@example.com", PASSWORD)).status_code == 403
    r = client.post(f"{API}/admin/demo-data/samples", headers=admin)
    assert r.status_code == 201, r.text
    assert {"label": "technician profiles", "count": 6} in r.json()["items"]
    assert client.post(f"{API}/admin/demo-data/samples", headers=admin).status_code == 409

    with SessionLocal() as db:
        assert add_sample_technicians(db) == 0
        assert dict(db.execute(select(ServiceCategory.slug, ServiceCategory.starting_price_cents)).all()) == prices_before
        assert db.scalar(select(TechnicianService.price_cents).where(TechnicianService.name == "Screen swap")) == real_before
        marcus = db.scalar(select(TechnicianProfile).where(TechnicianProfile.slug == "marcus-vance"))
        assert marcus.user.email == "marcus.vance@demo.koresha"
        assert marcus.user.phone is None and marcus.latitude is None and marcus.completed_jobs == 0
        assert marcus.services[0].price_cents == 6_300_000  # $45 → RWF 63,000
        assert marcus.user.city == "Gasabo, Kigali"


def test_live_site_labels_samples_lists_them_last_and_leaves_them_out_of_the_numbers(client, live_site):
    page = client.get(f"{API}/technicians", params={"limit": 50}).json()
    assert page["items"][0]["id"] == "real-tech"
    assert page["items"][0]["sample"] is False and page["items"][0]["bookable"] is True
    samples = page["items"][1:]
    assert len(samples) == 6
    assert all(c["sample"] and not c["bookable"] and not c["verified"] and c["completedJobs"] == 0 for c in samples)

    verified = client.get(f"{API}/technicians", params={"verifiedOnly": "true"}).json()
    assert [c["id"] for c in verified["items"]] == ["real-tech"]
    stats = client.get(f"{API}/stats").json()
    assert stats["verifiedTechnicians"] == 1 and stats["locations"] == ["Nyarugenge, Kigali"]
    laptops = client.get(f"{API}/categories/computer-laptop").json()
    assert laptops["technicianCount"] == 0
    assert client.get(f"{API}/technicians/marcus-vance").json()["sample"] is True


def test_live_site_refuses_booking_or_messaging_a_sample(client, live_site):
    customer = login(client, "buyer@example.com", PASSWORD)
    r = client.post(
        f"{API}/requests",
        headers=customer,
        json={
            "technicianId": "marcus-vance",
            "serviceName": "Full Laptop Diagnostic",
            "device": "Dell Latitude",
            "issue": "Won't charge.",
            "serviceMode": "In-shop",
            "contactName": "Buyer",
            "contact": "+250788000444",
        },
    )
    assert r.status_code == 409 and "sample profile" in r.json()["error"]["message"]
    r = client.post(f"{API}/conversations", headers=customer, json={"technicianId": "marcus-vance"})
    assert r.status_code == 409
    # Real technicians are unaffected.
    assert client.post(f"{API}/conversations", headers=customer, json={"technicianId": "real-tech"}).status_code == 200


def test_samples_are_bookable_in_development(client):
    card = client.get(f"{API}/technicians/marcus-vance").json()
    assert card["sample"] is True and card["bookable"] is True


def test_deleting_demo_data_removes_the_samples(client):
    admin = login(client, "owner@example.com", PASSWORD)
    r = client.post(f"{API}/admin/demo-data/delete", headers=admin, json={"confirm": "DELETE"})
    assert r.status_code == 200, r.text
    with SessionLocal() as db:
        assert db.scalar(select(func.count()).select_from(TechnicianProfile)) == 1
    assert [c["id"] for c in client.get(f"{API}/technicians").json()["items"]] == ["real-tech"]
