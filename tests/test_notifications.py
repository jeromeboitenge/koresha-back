"""Customer–technician journey: chat, reviews, in-app notifications and their email copies."""

from datetime import timedelta

import pytest
from conftest import ADMIN, API, login
from sqlalchemy import select

from app.core.db import SessionLocal
from app.core.security import utcnow
from app.models import User
from app.services import notify_email

CUSTOMER = "maya.lin@demo.koresha"
TECH = "kenji.sato@demo.koresha"


@pytest.fixture
def outbox(monkeypatch):
    """Deliver notification emails synchronously and record them instead of sending."""
    sent: list[dict] = []
    monkeypatch.setattr(notify_email, "dispatch", lambda job: job())
    monkeypatch.setattr(notify_email, "send_email", lambda **kw: sent.append(kw))
    return sent


def set_away(email: str) -> None:
    with SessionLocal() as db:
        user = db.scalar(select(User).where(User.email == email))
        user.last_seen_at = utcnow() - timedelta(hours=2)
        db.commit()


def to(sent: list[dict], email: str) -> list[dict]:
    return [m for m in sent if m["to"] == email]


def test_chat_before_booking_and_message_emails(client, outbox):
    customer, tech = login(client, CUSTOMER), login(client, TECH)

    # The customer starts a conversation from the technician's profile, before any booking.
    conv = client.post(f"{API}/conversations", headers=customer, json={"technicianId": "kenji-sato"}).json()
    set_away(TECH)
    r = client.post(f"{API}/conversations/{conv['id']}/messages", headers=customer, json={"body": "Do you repair HP LaserJets?"})
    assert r.status_code == 201

    # The technician gets the message in-app and by email (they were away).
    titles = [n["title"] for n in client.get(f"{API}/notifications", headers=tech).json()]
    assert "New message from Maya" in titles
    emails = to(outbox, TECH)
    assert len(emails) == 1 and emails[0]["subject"] == "New message from Maya"
    assert "Do you repair HP LaserJets?" in emails[0]["text"] and "section=messages" in emails[0]["text"]

    # The technician reads and replies; the customer sees the reply.
    thread = client.get(f"{API}/conversations/{conv['id']}/messages", headers=tech).json()
    assert thread[-1]["body"] == "Do you repair HP LaserJets?" and thread[-1]["mine"] is False
    client.post(f"{API}/conversations/{conv['id']}/messages", headers=tech, json={"body": "Yes, bring it Thursday."})
    reply = client.get(f"{API}/conversations/{conv['id']}/messages", headers=customer).json()[-1]
    assert reply["body"] == "Yes, bring it Thursday." and reply["mine"] is False

    # A second message while the first notification is still unread doesn't email again.
    outbox.clear()
    set_away(TECH)
    client.post(f"{API}/conversations/{conv['id']}/messages", headers=customer, json={"body": "Great, thanks!"})
    assert to(outbox, TECH) == []


def test_online_recipient_gets_no_message_email(client, outbox):
    customer, tech = login(client, CUSTOMER), login(client, TECH)
    conv = client.post(f"{API}/conversations", headers=tech, json={"requestId": None, "technicianId": None})
    assert conv.status_code == 422  # technicians reply in existing threads; they can't cold-message
    conv = client.post(f"{API}/conversations", headers=customer, json={"technicianId": "kenji-sato"}).json()
    client.get(f"{API}/notifications", headers=tech)  # mark the technician as online
    client.post(f"{API}/notifications/read-all", headers=tech)
    client.post(f"{API}/conversations/{conv['id']}/messages", headers=customer, json={"body": "Are you open now?"})
    assert to(outbox, TECH) == []


def test_repair_review_and_email_preferences(client, outbox):
    customer, tech = login(client, CUSTOMER), login(client, TECH)
    before = client.get(f"{API}/technicians/kenji-sato").json()

    r = client.post(
        f"{API}/requests",
        headers=customer,
        json={
            "technicianId": "kenji-sato",
            "serviceName": before["services"][0]["name"],
            "device": "HP LaserJet Pro",
            "issue": "Paper jams on every print job.",
            "serviceMode": "In-shop",
            "contactName": "Maya Lin",
            "contact": CUSTOMER,
            "preferredAt": (utcnow() + timedelta(days=2)).isoformat(),
        },
    )
    assert r.status_code == 201, r.text
    rid = r.json()["id"]
    assert to(outbox, TECH), "the technician is emailed about a new request"

    # Maya turns off repair-status emails: she still sees in-app notifications, but gets no email.
    assert client.patch(f"{API}/users/me", headers=customer, json={"preferences": {"requestUpdates": False}}).status_code == 200
    outbox.clear()
    assert client.post(f"{API}/requests/{rid}/status", headers=tech, json={"status": "accepted", "estimate": 80}).status_code == 200
    r = client.post(f"{API}/requests/{rid}/updates", headers=tech, json={"text": "Replaced the pickup roller.", "step": 3})
    assert r.status_code == 200 and r.json()["status"] == "in_progress"
    assert client.post(f"{API}/requests/{rid}/status", headers=tech, json={"status": "completed"}).status_code == 200
    assert to(outbox, CUSTOMER) == []
    titles = [n["title"] for n in client.get(f"{API}/notifications", headers=customer).json()]
    assert any("accepted" in t.lower() for t in titles)
    client.patch(f"{API}/users/me", headers=customer, json={"preferences": {"requestUpdates": True}})

    # The customer rates and comments; other customers see it on the public profile.
    outbox.clear()
    r = client.post(
        f"{API}/requests/{rid}/review", headers=customer, json={"rating": 5, "comment": "Fixed the jam in 20 minutes. Honest price."}
    )
    assert r.status_code == 201
    after = client.get(f"{API}/technicians/kenji-sato").json()
    assert after["reviewCount"] == before["reviewCount"] + 1
    assert any(rv["comment"] == "Fixed the jam in 20 minutes. Honest price." and rv["rating"] == 5 for rv in after["reviews"])
    assert [m["subject"] for m in to(outbox, TECH)] == ["New 5-star review"]


def test_admins_emailed_when_technician_ready_for_review(client, outbox):
    r = client.post(
        f"{API}/auth/register",
        json={
            "fullName": "Eric Mugisha",
            "email": "eric.ready@example.com",
            "password": "Strong#Pass2026",
            "role": "technician",
            "phone": "+250788000222",
            "city": "Kigali",
            "specialties": ["television"],
            "experienceYears": 6,
        },
    )
    body = r.json()
    headers = {"Authorization": f"Bearer {body['accessToken']}"}
    assert to(outbox, ADMIN) == []  # sign-up alone: in-app only
    client.post(f"{API}/auth/email/verify", headers=headers, json={"code": body["devCode"]})
    client.put(
        f"{API}/technician/me/photo",
        headers=headers,
        json={
            "image": "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
        },
    )
    assert to(outbox, ADMIN) == []
    client.put(f"{API}/technician/me/location", headers=headers, json={"latitude": -1.95, "longitude": 30.06, "accuracy": 10})
    emails = to(outbox, ADMIN)
    assert [m["subject"] for m in emails] == ["Technician ready for review"]
    assert "Eric Mugisha" in emails[0]["text"] and "section=verifications" in emails[0]["text"]


def test_rolled_back_actions_send_no_email(client, outbox):
    customer = login(client, CUSTOMER)
    # Reviewing a repair that isn't completed fails, so nothing is emailed.
    r = client.post(
        f"{API}/requests/00000000-0000-0000-0000-000000000000/review", headers=customer, json={"rating": 1, "comment": "nope nope"}
    )
    assert r.status_code in (404, 422)
    assert outbox == []
