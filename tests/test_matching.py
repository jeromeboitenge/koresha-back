"""Comparing quotes, review requests, measured response times, reliability, badges, review photos
and service areas."""

import uuid
from datetime import UTC, datetime, timedelta

from conftest import API, login
from sqlalchemy import select
from test_workflows import _new_request

from app.core.db import SessionLocal
from app.core.enums import AppointmentStatus
from app.core.security import utcnow
from app.models import Appointment, RepairRequest, TechnicianProfile
from app.services.ranking import badges
from app.services.review_requests import send_review_requests
from app.services.stats import refresh_technician_stats, response_label

PHOTO = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="


def _compare(client, customer, slugs, **overrides):
    payload = {
        "technicianIds": slugs,
        "category": "computer-laptop",
        "device": "Dell XPS 13",
        "issue": "The laptop shuts down after ten minutes of use.",
        "serviceMode": "In-shop",
        "contactName": "Jordan Ellis",
        "contact": "jordan.ellis@demo.koresha",
        "preferredAt": (datetime.now(UTC) + timedelta(days=3)).isoformat(),
    }
    payload.update(overrides)
    return client.post(f"{API}/requests/compare", headers=customer, json=payload)


def test_compare_quotes_and_choose_one(client, customer):
    r = _compare(client, customer, ["marcus-vance", "elena-rostova", "amara-mensah"])
    assert r.status_code == 201, r.text
    reqs = r.json()
    assert len(reqs) == 3
    assert {q["groupSize"] for q in reqs} == {3} and all(q["groupOpen"] for q in reqs)
    assert len({q["groupId"] for q in reqs}) == 1
    marcus, elena, amara = (
        next(q for q in reqs if q["technicianId"] == slug) for slug in ("marcus-vance", "elena-rostova", "amara-mensah")
    )

    # Each technician hears that the customer is comparing quotes.
    elena_headers = login(client, "elena.rostova@demo.koresha")
    notes = client.get(f"{API}/notifications", headers=elena_headers).json()
    assert any("comparing quotes from 3" in n["detail"] for n in notes)

    # Elena quotes; the customer accepts it, which closes the other two.
    assert client.post(f"{API}/requests/{elena['id']}/quote", headers=elena_headers, json={"amount": 40_000}).status_code == 200
    r = client.post(f"{API}/requests/{elena['id']}/quote/respond", headers=customer, json={"accept": True})
    assert r.status_code == 200 and r.json()["groupOpen"] is False
    for other in (marcus, amara):
        got = client.get(f"{API}/requests/{other['id']}", headers=customer).json()
        assert got["status"] == "cancelled" and got["groupOpen"] is False
    marcus_notes = client.get(f"{API}/notifications", headers=login(client, "marcus.vance@demo.koresha")).json()
    assert any("chose another technician" in n["title"] for n in marcus_notes)
    # Nothing left to choose.
    assert client.post(f"{API}/requests/{elena['id']}/choose", headers=customer).status_code == 409


def test_choose_without_a_quote(client, customer):
    reqs = _compare(client, customer, ["marcus-vance", "elena-rostova"]).json()
    r = client.post(f"{API}/requests/{reqs[1]['id']}/choose", headers=customer)
    assert r.status_code == 200 and r.json()["status"] == "pending" and r.json()["groupOpen"] is False
    assert client.get(f"{API}/requests/{reqs[0]['id']}", headers=customer).json()["status"] == "cancelled"
    # A single request is not part of a group.
    single = _new_request(client, customer).json()
    assert single["groupId"] is None and single["groupSize"] == 1
    assert client.post(f"{API}/requests/{single['id']}/choose", headers=customer).status_code == 409


def test_compare_validation(client, customer, technician):
    assert _compare(client, customer, ["marcus-vance"], category="no-such-thing").status_code == 422
    r = _compare(client, customer, ["marcus-vance", "elena-rostova"], serviceMode="On-site")
    assert r.status_code == 422 and "Marcus" in r.text
    assert _compare(client, customer, ["a", "b", "c", "d"]).status_code == 422
    assert _compare(client, technician, ["marcus-vance"]).status_code == 403


def _complete(client, customer, technician) -> str:
    rid = _new_request(client, customer).json()["id"]
    for st in ("accepted", "in_progress", "completed"):
        assert client.post(f"{API}/requests/{rid}/status", headers=technician, json={"status": st}).status_code == 200
    return rid


def test_review_request_is_sent_once_a_day_after_completion(client, customer, technician):
    rid = _complete(client, customer, technician)
    with SessionLocal() as db:
        send_review_requests(db)  # older seeded jobs may be due; ours (completed just now) isn't yet
        assert db.get(RepairRequest, uuid.UUID(rid)).review_requested_at is None
        req = db.get(RepairRequest, uuid.UUID(rid))
        req.completed_at = utcnow() - timedelta(days=2)
        db.commit()
        assert send_review_requests(db) == 1
        assert send_review_requests(db) == 0
    notes = client.get(f"{API}/notifications", headers=customer).json()
    assert any(n["link"] == f"/customer/dashboard?section=reviews&review={rid}" for n in notes)


def test_no_review_request_after_a_review(client, customer, technician):
    rid = _complete(client, customer, technician)
    assert client.post(f"{API}/requests/{rid}/review", headers=customer, json={"rating": 5, "comment": "Great work!"}).status_code == 201
    with SessionLocal() as db:
        req = db.get(RepairRequest, uuid.UUID(rid))
        req.completed_at = utcnow() - timedelta(days=2)
        db.commit()
        send_review_requests(db)
        assert db.get(RepairRequest, req.id).review_requested_at is None


def test_review_photos(client, customer, technician):
    rid = _complete(client, customer, technician)
    review = client.post(f"{API}/requests/{rid}/review", headers=customer, json={"rating": 4, "comment": "Works again."}).json()
    assert review["photos"] == []
    assert client.post(f"{API}/reviews/{review['id']}/photos", headers=technician, json={"image": PHOTO}).status_code == 404
    for n in range(1, 4):
        r = client.post(f"{API}/reviews/{review['id']}/photos", headers=customer, json={"image": PHOTO})
        assert r.status_code == 201, r.text
        assert len(r.json()["photos"]) == n
    assert client.post(f"{API}/reviews/{review['id']}/photos", headers=customer, json={"image": PHOTO}).status_code == 409
    r = client.delete(f"{API}/reviews/{review['id']}/photos/0", headers=customer)
    assert r.status_code == 200 and len(r.json()["photos"]) == 2
    profile = client.get(f"{API}/technicians/marcus-vance").json()
    assert any(rv["id"] == review["id"] and len(rv["photos"]) == 2 for rv in profile["reviews"])


def test_response_time_is_measured(client, customer, technician):
    for _ in range(3):
        rid = _new_request(client, customer).json()["id"]
        client.post(f"{API}/requests/{rid}/status", headers=technician, json={"status": "accepted"})
    with SessionLocal() as db:
        tech = db.scalar(select(TechnicianProfile).where(TechnicianProfile.slug == "marcus-vance"))
        refresh_technician_stats(db, tech)
        db.commit()
        assert tech.response_minutes is not None
        measured = tech.response_minutes
        assert tech.response_rate is not None
    card = client.get(f"{API}/technicians/marcus-vance").json()
    assert card["responseMinutes"] == measured and card["responseTime"] == response_label(measured)
    assert "reliability" not in card  # used for ranking only


def test_reliability_counts_cancellations_and_late_appointment_cancels(client, customer, technician):
    rids = []
    for _ in range(4):
        rid = _new_request(client, customer).json()["id"]
        client.post(f"{API}/requests/{rid}/status", headers=technician, json={"status": "accepted"})
        rids.append(rid)
    client.post(f"{API}/requests/{rids[0]}/status", headers=technician, json={"status": "cancelled"})
    # Free the technician's seeded bookings, which clash with "in five hours" at some times of day.
    with SessionLocal() as db:
        seeded = select(Appointment).join(RepairRequest, RepairRequest.id == Appointment.request_id)
        seeded = seeded.join(TechnicianProfile, TechnicianProfile.id == RepairRequest.technician_id)
        for booked in db.scalars(seeded.where(TechnicianProfile.slug == "marcus-vance", Appointment.status == AppointmentStatus.SCHEDULED)):
            booked.status = AppointmentStatus.CANCELLED
        db.commit()
    soon = datetime.now(UTC) + timedelta(hours=5)
    soon = soon.replace(minute=0, second=0, microsecond=0)
    appt = client.post(
        f"{API}/requests/{rids[1]}/appointments", headers=technician, json={"title": "Drop-off", "startsAt": soon.isoformat()}
    )
    assert appt.status_code == 201, appt.text
    r = client.patch(f"{API}/appointments/{appt.json()['id']}", headers=technician, json={"status": "cancelled"})
    assert r.status_code == 200
    with SessionLocal() as db:
        assert db.get(Appointment, uuid.UUID(appt.json()["id"])).late_cancel_by_technician is True
        tech = db.scalar(select(TechnicianProfile).where(TechnicianProfile.slug == "marcus-vance"))
        refresh_technician_stats(db, tech)
        assert tech.reliability is not None and tech.reliability < 1


def test_badges_and_labels():
    assert badges(4.9, 12, 150, 30, 0.95) == ["top_rated", "fast_responder", "repairs_100"]
    assert badges(5.0, 2, 10, 30, 0.5) == []  # too few reviews, too many missed replies
    assert response_label(None) is None
    assert response_label(45) == "Within an hour"
    assert response_label(150) == "Within 3 hours"
    assert response_label(60 * 30) == "Within 2 days"


def test_service_mode_and_travel_area_filter(client):
    on_site = client.get(f"{API}/technicians", params={"mode": "On-site", "limit": 100}).json()["items"]
    assert on_site and all("On-site" in t["serviceModes"] for t in on_site)

    elena = login(client, "elena.rostova@demo.koresha")
    r = client.patch(f"{API}/technician/me", headers=elena, json={"serviceRadiusKm": 5})
    assert r.status_code == 200 and r.json()["serviceRadiusKm"] == 5
    with SessionLocal() as db:
        tech = db.scalar(select(TechnicianProfile).where(TechnicianProfile.slug == "elena-rostova"))
        lat, lng = tech.latitude, tech.longitude
    near = client.get(f"{API}/technicians", params={"mode": "On-site", "lat": lat, "lng": lng, "limit": 100}).json()["items"]
    far = client.get(f"{API}/technicians", params={"mode": "On-site", "lat": lat + 1, "lng": lng, "limit": 100}).json()["items"]
    assert "elena-rostova" in {t["id"] for t in near}
    assert "elena-rostova" not in {t["id"] for t in far}  # ~111 km away, beyond her 5 km
    # Clearing the radius brings her back everywhere.
    assert client.patch(f"{API}/technician/me", headers=elena, json={"serviceRadiusKm": None}).status_code == 200
    far = client.get(f"{API}/technicians", params={"mode": "On-site", "lat": lat + 1, "lng": lng, "limit": 100}).json()["items"]
    assert "elena-rostova" in {t["id"] for t in far}
