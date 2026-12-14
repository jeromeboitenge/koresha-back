"""Notifications and the email policy.

Emails are limited, so only these are emailed: account codes (sign-up, password reset) and urgent,
time-sensitive items (an appointment or a needed repair within 24 hours). Everything else, including
every chat message, stays in the app's notification bell.
"""

import uuid
from datetime import timedelta

import pytest
from conftest import ADMIN, API, login
from sqlalchemy import update

from app.core.db import SessionLocal
from app.core.security import utcnow
from app.models import Appointment
from app.services import notify_email, verification
from app.services.email_templates import EmailContent, render
from app.services.reminders import send_due_reminders

CUSTOMER = "maya.lin@demo.koresha"
TECH = "kenji.sato@demo.koresha"
PNG = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="


@pytest.fixture
def outbox(monkeypatch):
    """Deliver notification emails synchronously and record them instead of sending."""
    sent: list[dict] = []
    monkeypatch.setattr(notify_email, "dispatch", lambda job: job())
    monkeypatch.setattr(notify_email, "send_email", lambda **kw: sent.append(kw))
    return sent


def to(sent: list[dict], email: str) -> list[dict]:
    return [m for m in sent if m["to"] == email]


def accepted_request(client, customer, tech, *, needed_in: timedelta = timedelta(days=3)) -> str:
    r = client.post(
        f"{API}/requests",
        headers=customer,
        json={
            "technicianId": "kenji-sato",
            "serviceName": client.get(f"{API}/technicians/kenji-sato").json()["services"][0]["name"],
            "device": "HP LaserJet Pro",
            "issue": "Paper jams on every print job.",
            "serviceMode": "In-shop",
            "contactName": "Maya Lin",
            "contact": CUSTOMER,
            "preferredAt": (utcnow() + needed_in).isoformat(),
        },
    )
    assert r.status_code == 201, r.text
    rid = r.json()["id"]
    assert client.post(f"{API}/requests/{rid}/status", headers=tech, json={"status": "accepted", "estimate": 80}).status_code == 200
    return rid


def test_chat_is_never_emailed(client, outbox):
    customer, tech = login(client, CUSTOMER), login(client, TECH)
    conv = client.post(f"{API}/conversations", headers=customer, json={"technicianId": "kenji-sato"}).json()
    assert (
        client.post(f"{API}/conversations/{conv['id']}/messages", headers=customer, json={"body": "Do you fix LaserJets?"}).status_code
        == 201
    )
    assert (
        client.post(f"{API}/conversations/{conv['id']}/messages", headers=tech, json={"body": "Yes, bring it Thursday."}).status_code == 201
    )

    # Both sides see the chat and get in-app notifications, but nobody is emailed.
    assert client.get(f"{API}/conversations/{conv['id']}/messages", headers=customer).json()[-1]["body"] == "Yes, bring it Thursday."
    assert "New message from Maya" in [n["title"] for n in client.get(f"{API}/notifications", headers=tech).json()]
    assert outbox == []


def test_request_emailed_only_when_needed_within_24_hours(client, outbox):
    customer, tech = login(client, CUSTOMER), login(client, TECH)
    accepted_request(client, customer, tech, needed_in=timedelta(days=3))
    assert to(outbox, TECH) == []  # not urgent: in-app only

    accepted_request(client, customer, tech, needed_in=timedelta(hours=6))
    urgent = to(outbox, TECH)
    assert [m["subject"] for m in urgent] == ["Urgent request from Maya Lin"]
    assert "Needed by" in urgent[0]["text"] and "HP LaserJet Pro" in urgent[0]["html"]

    # The technician can switch urgent-request emails off.
    client.patch(f"{API}/users/me", headers=tech, json={"preferences": {"requestUpdates": False}})
    outbox.clear()
    accepted_request(client, customer, tech, needed_in=timedelta(hours=6))
    assert to(outbox, TECH) == []
    client.patch(f"{API}/users/me", headers=tech, json={"preferences": {"requestUpdates": True}})


def test_status_changes_and_reviews_stay_in_app(client, outbox):
    customer, tech = login(client, CUSTOMER), login(client, TECH)
    rid = accepted_request(client, customer, tech)
    client.post(f"{API}/requests/{rid}/updates", headers=tech, json={"text": "Replaced the pickup roller.", "step": 3})
    assert client.post(f"{API}/requests/{rid}/status", headers=tech, json={"status": "completed"}).status_code == 200
    before = client.get(f"{API}/technicians/kenji-sato").json()["reviewCount"]
    r = client.post(
        f"{API}/requests/{rid}/review", headers=customer, json={"rating": 5, "comment": "Fixed the jam in 20 minutes. Honest price."}
    )
    assert r.status_code == 201

    profile = client.get(f"{API}/technicians/kenji-sato").json()
    assert profile["reviewCount"] == before + 1
    assert any(rv["comment"] == "Fixed the jam in 20 minutes. Honest price." for rv in profile["reviews"])
    assert "New 5-star review" in [n["title"] for n in client.get(f"{API}/notifications", headers=tech).json()]
    assert outbox == []


def test_appointments_emailed_only_when_close_and_reminded_once(client, outbox):
    customer, tech = login(client, CUSTOMER), login(client, TECH)
    rid = accepted_request(client, customer, tech)

    # Booked three days ahead: no email now.
    later = (utcnow() + timedelta(days=3)).replace(second=0, microsecond=0)
    appt = client.post(
        f"{API}/requests/{rid}/appointments", headers=customer, json={"title": "Drop-off", "startsAt": later.isoformat()}
    ).json()
    assert outbox == []

    # The demo seed books appointments at fixed times of day, so depending on when the tests run
    # some fall inside the windows below. Count them as reminded: this test is about its own.
    with SessionLocal() as db:
        db.execute(
            update(Appointment)
            .where(Appointment.id != uuid.UUID(appt["id"]), Appointment.reminder_sent_at.is_(None))
            .values(reminder_sent_at=utcnow())
        )
        db.commit()

    # The reminder job emails both people once it's under 24 hours away, and only once.
    with SessionLocal() as db:
        assert send_due_reminders(db, now=later - timedelta(hours=20)) == 1
        assert send_due_reminders(db, now=later - timedelta(hours=19)) == 0
    assert [m["subject"] for m in to(outbox, CUSTOMER)] == ["Reminder: Drop-off"]
    assert [m["subject"] for m in to(outbox, TECH)] == ["Reminder: Drop-off"]
    assert "When" in to(outbox, TECH)[0]["text"] and "Reference" in to(outbox, TECH)[0]["text"]

    # Booked for this afternoon: the other person is emailed right away, and not reminded again.
    outbox.clear()
    soon = (utcnow() + timedelta(hours=5)).replace(second=0, microsecond=0)
    r = client.post(f"{API}/requests/{rid}/appointments", headers=tech, json={"title": "Pickup", "startsAt": soon.isoformat()})
    assert r.status_code == 201, r.text
    assert [m["subject"] for m in to(outbox, CUSTOMER)] == ["New appointment"] and to(outbox, TECH) == []
    with SessionLocal() as db:
        send_due_reminders(db)
    assert "Reminder: Pickup" not in [m["subject"] for m in outbox]

    # Cancelling a near appointment is urgent too.
    outbox.clear()
    r = client.patch(f"{API}/appointments/{r.json()['id']}", headers=tech, json={"status": "cancelled"})
    assert r.status_code == 200
    assert [m["subject"] for m in to(outbox, CUSTOMER)] == ["Appointment cancelled"]

    # Cancelling one that's days away is not.
    outbox.clear()
    client.patch(f"{API}/appointments/{appt['id']}", headers=customer, json={"status": "cancelled"})
    assert outbox == []


def test_admins_get_onboarding_alerts_in_app_only(client, outbox):
    body = client.post(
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
    ).json()
    headers = {"Authorization": f"Bearer {body['accessToken']}"}
    client.post(f"{API}/auth/email/verify", headers=headers, json={"code": body["devCode"]})
    client.put(f"{API}/technician/me/photo", headers=headers, json={"image": PNG})
    client.put(f"{API}/technician/me/location", headers=headers, json={"latitude": -1.95, "longitude": 30.06, "accuracy": 10})
    titles = [n["title"] for n in client.get(f"{API}/notifications", headers=login(client, ADMIN)).json()]
    assert "Technician ready for review" in titles
    assert to(outbox, ADMIN) == []


def test_reminder_endpoint_needs_the_secret(client, monkeypatch):
    from app.api import internal
    from app.core.config import Settings

    assert client.post(f"{API}/internal/reminders").status_code == 404  # no secret configured
    monkeypatch.setattr(internal, "get_settings", lambda: Settings(cron_secret="s3cret-value"))
    assert client.post(f"{API}/internal/reminders", headers={"X-Cron-Secret": "wrong"}).status_code == 404
    r = client.post(f"{API}/internal/reminders", headers={"X-Cron-Secret": "s3cret-value"})
    assert r.status_code == 200 and "sent" in r.json()


def test_password_reset_email_uses_the_branded_card(client, monkeypatch):
    sent: list[dict] = []
    monkeypatch.setattr(verification, "send_email", lambda **kw: sent.append(kw))
    code = client.post(f"{API}/auth/password/forgot", json={"email": CUSTOMER}).json()["devCode"]
    assert len(sent) == 1
    email = sent[0]
    assert email["subject"] == f"{code} is your Koresha password reset code"
    assert "Reset your password" in email["html"] and f">{code}</div>" in email["html"] and "icon-192.png" in email["html"]
    assert code in email["text"] and "Never share this code" in email["text"]


def test_email_template_escapes_content():
    email = render(
        EmailContent(
            subject="Hi",
            preheader="Preview",
            heading="<script>alert(1)</script>",
            greeting_name='Ana "<b>"',
            paragraphs=["Line & more"],
            details=[("Device", "<img src=x>")],
            button=("Open", "https://koreshi.vercel.app/x?a=1&b=2"),
        ),
        "https://koreshi.vercel.app",
    )
    assert "<script>" not in email.html and "&lt;script&gt;" in email.html
    assert "<img src=x>" not in email.html
    assert 'href="https://koreshi.vercel.app/x?a=1&amp;b=2"' in email.html
    assert "Open: https://koreshi.vercel.app/x?a=1&b=2" in email.text


def test_demo_addresses_are_never_emailed(monkeypatch):
    from app.services import email as email_service

    calls: list[object] = []
    monkeypatch.setattr(email_service.urllib.request, "urlopen", lambda *a, **k: calls.append(a))
    email_service.send_email("jordan.ellis@demo.koresha", "Jordan", "Hi", "text", "<p>html</p>")
    assert calls == [] and not email_service.is_deliverable("someone@DEMO.koresha")
    assert email_service.is_deliverable("someone@gmail.com")
