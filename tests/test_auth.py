from conftest import API, CUSTOMER, login

from app.seed import DEMO_PASSWORD


def test_register_login_and_me(client):
    payload = {"fullName": "Test Person", "email": "Test.Person@Example.com", "password": "supersecret1"}
    r = client.post(f"{API}/auth/register", json=payload)
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["user"]["email"] == "test.person@example.com"
    assert body["user"]["role"] == "customer"
    assert "koresha_refresh" in r.cookies

    assert client.post(f"{API}/auth/register", json=payload).status_code == 409
    me = client.get(f"{API}/auth/me", headers={"Authorization": f"Bearer {body['accessToken']}"})
    assert me.json()["name"] == "Test Person"


def test_register_rejects_admin_role_and_weak_password(client):
    r = client.post(f"{API}/auth/register", json={"fullName": "X Y", "email": "x@y.co", "password": "short"})
    assert r.status_code == 422
    r = client.post(f"{API}/auth/register", json={"fullName": "X Y", "email": "x@y.co", "password": "longenough1", "role": "admin"})
    assert r.status_code == 422


def test_technician_registration_creates_pending_profile(client):
    r = client.post(
        f"{API}/auth/register",
        json={
            "fullName": "New Tech",
            "email": "new.tech@example.com",
            "password": "longenough1",
            "role": "technician",
            "city": "Austin, TX",
            "phone": "(512) 555-0000",
            "specialties": ["audio"],
            "experienceYears": 4,
        },
    )
    assert r.status_code == 201, r.text
    user = r.json()["user"]
    assert user["role"] == "technician" and user["verificationStatus"] == "pending" and user["technicianSlug"] == "new-tech"


def test_wrong_password_is_rejected(client):
    r = client.post(f"{API}/auth/login", json={"email": CUSTOMER, "password": "nope-nope"})
    assert r.status_code == 401
    assert r.json()["error"]["message"] == "Incorrect email or password"


def test_refresh_rotates_and_detects_reuse(client):
    client.post(f"{API}/auth/login", json={"email": CUSTOMER, "password": DEMO_PASSWORD})
    old = client.cookies.get("koresha_refresh")
    r = client.post(f"{API}/auth/refresh")
    assert r.status_code == 200 and r.json()["accessToken"]
    new = client.cookies.get("koresha_refresh")
    assert new and new != old

    # A replay inside the grace window (parallel tabs) is tolerated...
    client.cookies.clear()
    client.cookies.set("koresha_refresh", old, path="/api/v1/auth")
    r = client.post(f"{API}/auth/refresh")
    assert r.status_code == 200
    new = r.cookies.get("koresha_refresh")

    # ...but a replay after it revokes the session, so the fresh token stops working too.
    from datetime import timedelta

    from app.core.db import SessionLocal
    from app.core.security import hash_token
    from app.models import RefreshToken

    with SessionLocal() as db:
        row = db.query(RefreshToken).filter(RefreshToken.token_hash == hash_token(old)).one()
        row.consumed_at = row.consumed_at - timedelta(minutes=5)
        db.commit()
    client.cookies.clear()
    client.cookies.set("koresha_refresh", old, path="/api/v1/auth")
    assert client.post(f"{API}/auth/refresh").status_code == 401
    client.cookies.clear()
    client.cookies.set("koresha_refresh", new, path="/api/v1/auth")
    assert client.post(f"{API}/auth/refresh").status_code == 401


def test_refresh_requires_client_header(client):
    client.post(f"{API}/auth/login", json={"email": CUSTOMER, "password": DEMO_PASSWORD})
    r = client.post(f"{API}/auth/refresh", headers={"X-Koresha-Client": ""})
    assert r.status_code == 400


def test_logout_revokes_access_token(client):
    headers = login(client, CUSTOMER)
    assert client.post(f"{API}/auth/logout").status_code == 200
    assert client.get(f"{API}/auth/me", headers=headers).status_code == 401


def test_password_reset_flow(client):
    client.post(f"{API}/auth/register", json={"fullName": "Reset Me", "email": "reset@example.com", "password": "original-pass"})
    old_session = login(client, "reset@example.com", "original-pass")

    r = client.post(f"{API}/auth/password/forgot", json={"email": "reset@example.com"})
    assert r.status_code == 200
    code = r.json()["devCode"]
    assert code and len(code) == 6

    wrong = "000000" if code != "000000" else "111111"
    r = client.post(f"{API}/auth/password/reset", json={"email": "reset@example.com", "code": wrong, "newPassword": "brand-new-pass"})
    assert r.status_code == 400 and "attempts left" in r.json()["error"]["message"]

    r = client.post(f"{API}/auth/password/reset", json={"email": "reset@example.com", "code": code, "newPassword": "brand-new-pass"})
    assert r.status_code == 200
    # The code is single-use.
    r = client.post(f"{API}/auth/password/reset", json={"email": "reset@example.com", "code": code, "newPassword": "another-pass"})
    assert r.status_code == 400

    # Every earlier session is signed out; the new password works, the old one doesn't.
    assert client.get(f"{API}/auth/me", headers=old_session).status_code == 401
    assert client.post(f"{API}/auth/login", json={"email": "reset@example.com", "password": "original-pass"}).status_code == 401
    me = client.get(f"{API}/auth/me", headers=login(client, "reset@example.com", "brand-new-pass")).json()
    assert me["emailVerified"] is True  # reading the emailed code proves the address


def test_password_reset_reveals_no_accounts(client):
    known = client.post(f"{API}/auth/password/forgot", json={"email": "jordan.ellis@demo.koresha"}).json()
    ghost = client.post(f"{API}/auth/password/forgot", json={"email": "ghost@example.com"}).json()
    assert known["message"] == ghost["message"] and ghost["devCode"] is None
    # A second request inside the cooldown answers the same way instead of "please wait".
    again = client.post(f"{API}/auth/password/forgot", json={"email": "jordan.ellis@demo.koresha"})
    assert again.status_code == 200 and again.json()["message"] == known["message"] and again.json()["devCode"] is None
    # Unknown email on reset fails exactly like a wrong code.
    r = client.post(f"{API}/auth/password/reset", json={"email": "ghost@example.com", "code": "123456", "newPassword": "whatever-123"})
    assert r.status_code == 400 and r.json()["error"]["message"] == "That code is incorrect or has expired. Request a new one."


def test_email_verification_code_cannot_reset_password(client):
    r = client.post(
        f"{API}/auth/register",
        json={
            "fullName": "Purpose Check",
            "email": "purpose@example.com",
            "password": "original-pass",
            "role": "technician",
            "phone": "+250780000000",
            "city": "Kigali",
            "specialties": ["audio"],
            "experienceYears": 2,
        },
    )
    verify_code = r.json()["devCode"]
    r = client.post(
        f"{API}/auth/password/reset", json={"email": "purpose@example.com", "code": verify_code, "newPassword": "hijacked-pass"}
    )
    assert r.status_code == 400


def test_change_password_and_profile_update(client):
    client.post(f"{API}/auth/register", json={"fullName": "Change Me", "email": "change@example.com", "password": "original-pass"})
    headers = login(client, "change@example.com", "original-pass")
    other = login(client, "change@example.com", "original-pass")
    r = client.post(f"{API}/auth/password/change", headers=headers, json={"currentPassword": "wrong", "newPassword": "new-password-1"})
    assert r.status_code == 400
    r = client.post(
        f"{API}/auth/password/change", headers=headers, json={"currentPassword": "original-pass", "newPassword": "new-password-1"}
    )
    assert r.status_code == 200
    assert client.get(f"{API}/auth/me", headers=other).status_code == 401  # other device signed out
    r = client.patch(
        f"{API}/users/me", headers=headers, json={"fullName": "Changed Name", "city": "Denver, CO", "preferences": {"marketing": True}}
    )
    assert r.json()["name"] == "Changed Name" and r.json()["preferences"]["marketing"] is True
    sessions = client.get(f"{API}/auth/sessions", headers=headers).json()
    assert any(s["current"] for s in sessions)
