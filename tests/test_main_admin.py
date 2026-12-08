"""MAIN_ADMIN_EMAIL: the platform owner is always an administrator, once they prove the email is theirs."""

import pytest
from conftest import ADMIN, API, TECHNICIAN, login
from sqlalchemy import select

from app.core import config
from app.core.db import SessionLocal
from app.core.enums import AccountStatus, UserRole
from app.core.security import hash_password, utcnow
from app.models import User
from app.services.core import apply_main_admin, ensure_main_admin


@pytest.fixture
def owner_email(monkeypatch, request):
    """A fresh owner address per test, configured as MAIN_ADMIN_EMAIL."""
    email = f"owner.{request.node.name.replace('_', '-')}@example.com"
    settings = config.Settings(main_admin_email=email)
    monkeypatch.setattr(config, "get_settings", lambda: settings)
    return email


def role_of(email: str) -> UserRole:
    with SessionLocal() as db:
        return db.scalar(select(User.role).where(User.email == email))


def test_signing_up_with_the_owner_email_does_not_grant_admin(client, owner_email):
    OWNER = owner_email  # noqa: N806
    r = client.post(f"{API}/auth/register", json={"fullName": "Not The Owner", "email": OWNER, "password": "Imposter#2026"})
    assert r.status_code == 201 and r.json()["user"]["role"] == "customer"
    headers = login(client, OWNER, "Imposter#2026")
    assert client.get(f"{API}/auth/me", headers=headers).json()["role"] == "customer"
    assert client.get(f"{API}/admin/stats", headers=headers).status_code == 403

    # Proving the address (a password reset by emailed code) makes the account the main admin.
    code = client.post(f"{API}/auth/password/forgot", json={"email": OWNER}).json()["devCode"]
    assert (
        client.post(f"{API}/auth/password/reset", json={"email": OWNER, "code": code, "newPassword": "Owner#Pass2026"}).status_code == 200
    )
    assert role_of(OWNER) == UserRole.ADMIN
    headers = login(client, OWNER, "Owner#Pass2026")
    assert client.get(f"{API}/auth/me", headers=headers).json()["role"] == "admin"
    assert client.get(f"{API}/admin/stats", headers=headers).status_code == 200


def test_startup_promotes_and_reactivates_the_owner(client, owner_email):
    OWNER = owner_email  # noqa: N806
    with SessionLocal() as db:
        db.add(
            User(
                email=OWNER,
                password_hash=hash_password("Owner#Pass2026"),
                first_name="Main",
                last_name="Owner",
                role=UserRole.CUSTOMER,
                status=AccountStatus.SUSPENDED,
                email_verified_at=utcnow(),
                preferences={},
            )
        )
        db.commit()
        ensure_main_admin(db)
    with SessionLocal() as db:
        owner = db.scalar(select(User).where(User.email == OWNER))
        assert owner.role == UserRole.ADMIN and owner.status == AccountStatus.ACTIVE

    # Even if another admin suspends the owner, signing in restores the account.
    with SessionLocal() as db:
        db.scalar(select(User).where(User.email == OWNER)).status = AccountStatus.SUSPENDED
        db.commit()
    assert client.get(f"{API}/auth/me", headers=login(client, OWNER, "Owner#Pass2026")).json()["role"] == "admin"


def test_technician_accounts_are_never_converted(client, monkeypatch):
    settings = config.Settings(main_admin_email=TECHNICIAN)
    monkeypatch.setattr(config, "get_settings", lambda: settings)
    headers = login(client, TECHNICIAN)
    assert client.get(f"{API}/auth/me", headers=headers).json()["role"] == "technician"


def test_empty_setting_turns_it_off(monkeypatch):
    monkeypatch.setattr(config, "get_settings", lambda: config.Settings(main_admin_email=""))
    with SessionLocal() as db:
        jordan = db.scalar(select(User).where(User.email == "jordan.ellis@demo.koresha"))
        assert apply_main_admin(jordan) is False and jordan.role == UserRole.CUSTOMER
        db.rollback()


def test_existing_admins_are_unaffected(client, owner_email):
    assert client.get(f"{API}/auth/me", headers=login(client, ADMIN)).json()["role"] == "admin"


def test_owner_becomes_admin_when_verifying_the_signup_code(client, owner_email):
    body = client.post(f"{API}/auth/register", json={"fullName": "Main Owner", "email": owner_email, "password": "Owner#Pass2026"}).json()
    assert body["user"]["role"] == "customer" and body["user"]["emailVerified"] is False
    headers = {"Authorization": f"Bearer {body['accessToken']}"}
    r = client.post(f"{API}/auth/email/verify", headers=headers, json={"code": body["devCode"]})
    assert r.status_code == 200 and r.json()["role"] == "admin" and r.json()["emailVerified"] is True
    assert client.get(f"{API}/admin/stats", headers=login(client, owner_email, "Owner#Pass2026")).status_code == 200
