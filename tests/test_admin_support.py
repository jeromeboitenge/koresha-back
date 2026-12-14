"""Administrators add people, reset passwords, and see an account read-only exactly as its owner does."""

import uuid

from conftest import API, CUSTOMER, TECHNICIAN, login
from sqlalchemy import select

from app.core.db import SessionLocal
from app.models import ActivityEvent, Conversation, Message, TechnicianProfile, User


def user_id(email: str) -> str:
    with SessionLocal() as db:
        return str(db.scalar(select(User.id).where(User.email == email)))


def logged(action: str) -> list[str]:
    with SessionLocal() as db:
        return list(db.scalars(select(ActivityEvent.detail).where(ActivityEvent.action == action)))


# ------------------------------------------------------------------ adding people


def test_only_admins_can_add_people(client, customer, technician):
    body = {"fullName": "Nobody", "email": "nobody@example.com", "role": "admin"}
    for headers in (customer, technician):
        assert client.post(f"{API}/admin/users", headers=headers, json=body).status_code == 403


def test_admin_adds_a_customer_who_signs_in_with_the_temporary_password(client, admin):
    r = client.post(
        f"{API}/admin/users",
        headers=admin,
        json={"fullName": "Aline Uwase", "email": "Aline.Uwase@Example.com", "role": "customer", "city": "Kigali"},
    )
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["user"]["email"] == "aline.uwase@example.com"
    assert body["user"]["role"] == "customer"
    password = body["temporaryPassword"]
    assert len(password) >= 12

    r = client.post(f"{API}/auth/login", json={"email": "aline.uwase@example.com", "password": password})
    assert r.status_code == 200, r.text
    assert r.json()["user"]["emailVerified"] is True
    assert any("Aline Uwase" in d for d in logged("user.created"))

    again = client.post(
        f"{API}/admin/users", headers=admin, json={"fullName": "Copy", "email": "ALINE.uwase@example.com", "role": "customer"}
    )
    assert again.status_code == 409


def test_admin_adds_a_technician_and_an_administrator(client, admin):
    base = {"fullName": "Eric Habimana", "email": "eric.tech@example.com", "role": "technician"}
    assert client.post(f"{API}/admin/users", headers=admin, json=base).status_code == 422
    full = base | {"city": "Huye", "phone": "+250788111222", "specialties": ["computer-laptop"], "experienceYears": 4}
    assert client.post(f"{API}/admin/users", headers=admin, json=full | {"specialties": ["time-travel"]}).status_code == 422

    r = client.post(f"{API}/admin/users", headers=admin, json=full)
    assert r.status_code == 201, r.text
    assert r.json()["user"]["technicianSlug"] == "eric-habimana"
    assert r.json()["user"]["verification"] == "pending"
    with SessionLocal() as db:
        profile = db.scalar(select(TechnicianProfile).where(TechnicianProfile.slug == "eric-habimana"))
        assert profile.category_slugs == ["computer-laptop"] and profile.years_experience == 4

    r = client.post(
        f"{API}/admin/users", headers=admin, json={"fullName": "Second Admin", "email": "second.admin@example.com", "role": "admin"}
    )
    assert r.status_code == 201, r.text
    headers = login(client, "second.admin@example.com", r.json()["temporaryPassword"])
    assert client.get(f"{API}/admin/stats", headers=headers).status_code == 200


# ------------------------------------------------------------------ password reset


def test_admin_resets_a_password_and_signs_the_person_out(client, admin):
    created = client.post(
        f"{API}/admin/users", headers=admin, json={"fullName": "Lost Access", "email": "lost@example.com", "role": "customer"}
    )
    first = created.json()["temporaryPassword"]
    old_session = login(client, "lost@example.com", first)

    r = client.post(f"{API}/admin/users/{created.json()['user']['id']}/password", headers=admin)
    assert r.status_code == 200, r.text
    new = r.json()["temporaryPassword"]
    assert new != first
    assert client.get(f"{API}/auth/me", headers=old_session).status_code == 401
    assert client.post(f"{API}/auth/login", json={"email": "lost@example.com", "password": first}).status_code == 401
    login(client, "lost@example.com", new)


def test_admins_cannot_reset_their_own_or_another_admins_password(client, admin):
    me = client.get(f"{API}/auth/me", headers=admin).json()["id"]
    assert client.post(f"{API}/admin/users/{me}/password", headers=admin).status_code == 409
    other = client.post(f"{API}/admin/users", headers=admin, json={"fullName": "Peer Admin", "email": "peer@example.com", "role": "admin"})
    assert client.post(f"{API}/admin/users/{other.json()['user']['id']}/password", headers=admin).status_code == 403


# ------------------------------------------------------------------ support view


def test_support_view_shows_the_account_as_its_owner_sees_it(client, admin, customer):
    r = client.post(f"{API}/admin/users/{user_id(CUSTOMER)}/support-view", headers=admin)
    assert r.status_code == 200, r.text
    view = {"Authorization": f"Bearer {r.json()['accessToken']}"}
    assert r.json()["user"]["email"] == CUSTOMER
    assert r.json()["expiresIn"] == 30 * 60

    assert client.get(f"{API}/auth/me", headers=view).json()["email"] == CUSTOMER
    assert client.get(f"{API}/requests", headers=view).json() == client.get(f"{API}/requests", headers=customer).json()

    # The owner sees the support session among their signed-in devices.
    devices = [d["device"] for d in client.get(f"{API}/auth/sessions", headers=customer).json()]
    assert any(d.startswith("Koresha support (read-only)") for d in devices)
    assert any("Claire Sutton" in d and "customer" not in d for d in logged("support.view"))


def test_support_view_is_read_only(client, admin):
    view = {
        "Authorization": f"Bearer {client.post(f'{API}/admin/users/{user_id(CUSTOMER)}/support-view', headers=admin).json()['accessToken']}"
    }
    for method, path, body in (
        ("post", "/conversations", {"technicianId": "marcus-vance"}),
        ("patch", "/users/me", {"city": "Musanze"}),
        ("put", "/saved-technicians/kenji-sato", None),
        ("post", "/notifications/read-all", None),
        ("post", "/auth/password/change", {"currentPassword": "x", "newPassword": "Another#Pass2026"}),
    ):
        r = getattr(client, method)(f"{API}{path}", headers=view, **({"json": body} if body is not None else {}))
        assert r.status_code == 403, (path, r.text)
        assert "read-only" in r.json()["error"]["message"]


def test_support_view_does_not_mark_messages_read_or_show_the_person_online(client, admin, technician):
    tech_id = user_id(TECHNICIAN)
    with SessionLocal() as db:
        conv = db.scalar(select(Conversation).where(Conversation.technician_user_id == uuid.UUID(tech_id)))
        db.add(Message(conversation_id=conv.id, sender_id=conv.customer_id, body="Are you open on Saturday?"))
        db.execute(User.__table__.update().where(User.id == conv.technician_user_id).values(last_seen_at=None))
        db.commit()
        conv_id = conv.id

    view = {"Authorization": f"Bearer {client.post(f'{API}/admin/users/{tech_id}/support-view', headers=admin).json()['accessToken']}"}
    r = client.get(f"{API}/conversations/{conv_id}/messages", headers=view)
    assert r.status_code == 200, r.text
    with SessionLocal() as db:
        unread = db.scalars(select(Message).where(Message.conversation_id == conv_id, Message.read_at.is_(None))).all()
        assert unread, "support view must leave messages unread"
        assert db.scalar(select(User.last_seen_at).where(User.id == conv.technician_user_id)) is None


def test_support_view_can_be_ended_and_is_not_for_administrators(client, admin, customer):
    view = {
        "Authorization": f"Bearer {client.post(f'{API}/admin/users/{user_id(CUSTOMER)}/support-view', headers=admin).json()['accessToken']}"
    }
    assert client.post(f"{API}/auth/support-view/end", headers=view).status_code == 200
    assert client.get(f"{API}/auth/me", headers=view).status_code == 401
    # A normal session can't "end a support view".
    assert client.post(f"{API}/auth/support-view/end", headers=customer).status_code == 409

    me = client.get(f"{API}/auth/me", headers=admin).json()["id"]
    assert client.post(f"{API}/admin/users/{me}/support-view", headers=admin).status_code == 409
    peer = client.post(
        f"{API}/admin/users", headers=admin, json={"fullName": "View Peer", "email": "viewpeer@example.com", "role": "admin"}
    )
    assert client.post(f"{API}/admin/users/{peer.json()['user']['id']}/support-view", headers=admin).status_code == 403
    assert client.post(f"{API}/admin/users/{user_id(TECHNICIAN)}/support-view", headers=customer).status_code == 403


def test_support_view_works_for_a_suspended_account(client, admin):
    created = client.post(
        f"{API}/admin/users", headers=admin, json={"fullName": "Paused Person", "email": "paused@example.com", "role": "customer"}
    )
    uid = created.json()["user"]["id"]
    r = client.patch(f"{API}/admin/users/{uid}/status", headers=admin, json={"status": "suspended", "reason": "Reported spam"})
    assert r.status_code == 200, r.text
    view = {"Authorization": f"Bearer {client.post(f'{API}/admin/users/{uid}/support-view', headers=admin).json()['accessToken']}"}
    assert client.get(f"{API}/auth/me", headers=view).status_code == 200
