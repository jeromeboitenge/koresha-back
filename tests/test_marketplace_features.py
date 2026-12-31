"""Posted problems and offers, handover codes, itemised prices, free second repairs, proof of work,
yearly verification, saved devices, businesses and invitations."""

import uuid
from datetime import timedelta

import pytest
from conftest import API, login
from sqlalchemy import select, update
from test_disputes import PROBLEM, _completed
from test_matching import PHOTO
from test_workflows import _new_request

from app.core.config import get_settings
from app.core.db import SessionLocal
from app.core.security import utcnow
from app.models import Dispute, JobPost, RepairRequest, TechnicianProfile, User
from app.services.claims import escalate_late_claims
from app.services.job_posts import expire_posts
from app.services.renewals import renew_verifications

ELENA, MAYA = "elena.rostova@demo.koresha", "maya.lin@demo.koresha"


def _notes(client, headers) -> list[str]:
    return [n["title"] for n in client.get(f"{API}/notifications", headers=headers).json()]


def _post(client, headers, **overrides):
    body = {
        "category": "computer-laptop",
        "device": "HP EliteBook",
        "issue": "It turns off after ten minutes of use.",
        "serviceMode": "In-shop",
        "area": "Kimironko, Kigali",
        "contactName": "Jordan Ellis",
        "contact": "0788123456",
    }
    return client.post(f"{API}/job-posts", headers=headers, json=body | overrides)


OFFER = {
    "items": [
        {"kind": "labour", "label": "Work", "amount": 15000},
        {"kind": "part", "label": "Fan", "amount": 20000, "partType": "compatible"},
    ],
    "message": "I have this fan in stock.",
    "readyIn": "Tomorrow",
    "warrantyDays": 90,
}


# ------------------------------------------------------------------- posts and offers


def test_post_offers_and_choice(client, customer, technician):
    r = _post(client, customer)
    assert r.status_code == 201, r.text
    post = r.json()
    r = client.post(f"{API}/job-posts/{post['id']}/photos", headers=customer, json={"image": PHOTO})
    assert r.status_code == 201 and len(r.json()["photos"]) == 1
    assert "New job: HP EliteBook" in _notes(client, technician)

    # The technician sees the job without the customer's full name, contact or other offers.
    seen = next(p for p in client.get(f"{API}/job-posts", headers=technician).json() if p["id"] == post["id"])
    assert seen["customerName"] == "Jordan" and "contact" not in seen and "0788123456" not in str(seen)
    elena = login(client, ELENA)
    assert client.put(f"{API}/job-posts/{post['id']}/offer", headers=elena, json={"amount": 50000, "warrantyDays": 30}).status_code == 200
    r = client.put(f"{API}/job-posts/{post['id']}/offer", headers=technician, json=OFFER)
    assert r.status_code == 200, r.text
    assert r.json()["offerCount"] == 2 and [o["technicianId"] for o in r.json()["offers"]] == ["marcus-vance"]
    # Sending again changes the same offer.
    client.put(f"{API}/job-posts/{post['id']}/offer", headers=technician, json=OFFER | {"readyIn": "Today"})
    got = client.get(f"{API}/job-posts/{post['id']}", headers=customer).json()
    assert len(got["offers"]) == 2
    offer = next(o for o in got["offers"] if o["technicianId"] == "marcus-vance")
    assert offer["amount"] == 35000 and offer["readyIn"] == "Today" and offer["items"][1]["partType"] == "compatible"

    # Only the owner chooses.
    outsider = login(client, MAYA)
    choose = f"{API}/job-posts/{post['id']}/offers/{offer['id']}/choose"
    assert client.post(choose, headers=outsider).status_code == 404
    assert client.get(f"{API}/job-posts/{post['id']}", headers=outsider).status_code == 404
    r = client.post(choose, headers=customer)
    assert r.status_code == 200 and r.json()["status"] == "filled", r.text
    assert client.post(choose, headers=customer).status_code == 409
    assert client.put(f"{API}/job-posts/{post['id']}/offer", headers=elena, json={"amount": 1000, "warrantyDays": 0}).status_code == 409
    assert "Jordan chose another technician" in _notes(client, elena)

    # It became an accepted repair with the offer's price, lines, photo and warranty.
    req = client.get(f"{API}/requests/{r.json()['requestId']}", headers=technician).json()
    assert req["status"] == "accepted" and req["estimate"] == 35000 and req["contact"] == "0788123456"
    assert len(req["priceItems"]) == 2 and len(req["photos"]) == 1
    for step in ("in_progress", "completed"):
        assert client.post(f"{API}/requests/{req['id']}/status", headers=technician, json={"status": step}).status_code == 200
    receipt = client.get(f"{API}/requests/{req['id']}/receipt", headers=customer).json()
    assert receipt["warrantyDays"] == 90 and [i["label"] for i in receipt["items"]] == ["Work", "Fan"]


def test_only_matching_verified_technicians_can_offer(client, customer, technician, admin):
    post = _post(client, customer, category="computer-laptop", latitude=-1.95, longitude=30.06).json()
    with SessionLocal() as db:
        marcus = db.scalar(select(TechnicianProfile).where(TechnicianProfile.slug == "marcus-vance"))
        before = marcus.latitude, marcus.longitude
        marcus.latitude, marcus.longitude = -2.6, 29.74  # Huye, about 80 km away
        db.commit()
    assert client.put(f"{API}/job-posts/{post['id']}/offer", headers=technician, json=OFFER).status_code == 404
    with SessionLocal() as db:
        db.execute(
            update(TechnicianProfile).where(TechnicianProfile.slug == "marcus-vance").values(latitude=before[0], longitude=before[1])
        )
        db.execute(update(TechnicianProfile).where(TechnicianProfile.slug == "marcus-vance").values(verification_status="pending"))
        db.commit()
    try:
        assert client.put(f"{API}/job-posts/{post['id']}/offer", headers=technician, json=OFFER).status_code == 403
        assert post["id"] not in [p["id"] for p in client.get(f"{API}/job-posts", headers=technician).json()]
    finally:
        with SessionLocal() as db:
            db.execute(update(TechnicianProfile).where(TechnicianProfile.slug == "marcus-vance").values(verification_status="verified"))
            db.commit()
    assert client.post(f"{API}/job-posts", headers=technician, json={}).status_code == 403
    assert client.post(f"{API}/job-posts/{post['id']}/cancel", headers=customer).json()["status"] == "cancelled"


def test_post_limits_and_expiry(client, customer, technician):
    for p in client.get(f"{API}/job-posts", headers=customer).json():
        if p["status"] == "open":
            client.post(f"{API}/job-posts/{p['id']}/cancel", headers=customer)
    ids = [_post(client, customer).json()["id"] for _ in range(5)]
    assert _post(client, customer).status_code == 409
    client.put(f"{API}/job-posts/{ids[0]}/offer", headers=technician, json=OFFER)
    client.put(f"{API}/job-posts/{ids[1]}/offer", headers=technician, json=OFFER)
    assert client.delete(f"{API}/job-posts/{ids[1]}/offer", headers=technician).status_code == 200
    with SessionLocal() as db:
        assert expire_posts(db, utcnow()) == 0
        db.execute(update(JobPost).values(expires_at=utcnow() - timedelta(minutes=1)))
        db.commit()
    # Even before the scheduled job runs, an old post takes no offers.
    assert client.put(f"{API}/job-posts/{ids[2]}/offer", headers=technician, json=OFFER).status_code == 409
    with SessionLocal() as db:
        assert expire_posts(db, utcnow()) == 5
        assert expire_posts(db, utcnow()) == 0
    first = client.get(f"{API}/job-posts/{ids[0]}", headers=customer).json()
    assert first["status"] == "expired" and first["offers"][0]["status"] == "closed"
    assert client.get(f"{API}/job-posts/{ids[1]}", headers=customer).json()["offers"] == []


# --------------------------------------------------------------------------- handover


def _accepted(client, customer, technician, **overrides) -> dict:
    rid = _new_request(client, customer, **overrides).json()["id"]
    r = client.post(f"{API}/requests/{rid}/status", headers=technician, json={"status": "accepted"})
    assert r.status_code == 200
    return client.get(f"{API}/requests/{rid}", headers=customer).json()


def test_handover_codes(client, customer, technician, admin):
    job = _accepted(client, customer, technician)
    url = f"{API}/requests/{job['id']}"
    first = job["handover"]["code"]
    assert job["handover"]["next"] == "received" and len(first) == 6
    # Neither the technician nor an administrator is ever sent the code.
    for headers in (technician, admin):
        assert client.get(url, headers=headers).json()["handover"]["code"] is None
    assert client.post(f"{url}/handover", headers=customer, json={"code": first}).status_code == 403
    assert client.post(f"{url}/photos", headers=technician, json={"image": PHOTO, "stage": "returned"}).status_code == 409
    photo = client.post(f"{url}/photos", headers=technician, json={"image": PHOTO, "stage": "received"}).json()["photos"][0]
    assert photo["stage"] == "received"
    r = client.post(f"{url}/handover", headers=technician, json={"code": first})
    assert r.status_code == 200 and r.json()["handover"]["receivedAt"] and r.json()["handover"]["next"] == "returned"
    assert client.delete(f"{url}/photos/{photo['id']}", headers=technician).status_code == 409  # evidence stays

    # The first code doesn't work for the return, and guessing locks it.
    second = client.get(url, headers=customer).json()["handover"]["code"]
    wrong = next(c for c in ("000000", "111111") if c != second)
    for left in (4, 3, 2, 1):
        r = client.post(f"{url}/handover", headers=technician, json={"code": wrong})
        assert r.status_code == 422 and str(left) in r.json()["error"]["message"]
    client.post(f"{url}/handover", headers=technician, json={"code": wrong})
    assert client.post(f"{url}/handover", headers=technician, json={"code": second}).status_code == 409
    assert client.get(url, headers=customer).json()["handover"]["locked"] is True
    assert client.post(f"{url}/handover/new-code", headers=technician).status_code == 403
    third = client.post(f"{url}/handover/new-code", headers=customer).json()["handover"]["code"]
    r = client.post(f"{url}/handover", headers=technician, json={"code": third})
    assert r.status_code == 200 and r.json()["handover"]["returnedAt"] and r.json()["handover"]["next"] is None


def test_no_handover_for_home_visits(client, customer, technician):
    with SessionLocal() as db:
        db.execute(update(TechnicianProfile).where(TechnicianProfile.slug == "marcus-vance").values(service_modes=["In-shop", "On-site"]))
        db.commit()
    job = _accepted(client, customer, technician, serviceMode="On-site")
    assert job["handover"]["next"] is None and job["handover"]["code"] is None
    assert client.post(f"{API}/requests/{job['id']}/handover", headers=technician, json={"code": "123456"}).status_code == 409


# --------------------------------------------------------------------- itemised prices


def test_itemised_quote(client, customer, technician):
    job = _accepted(client, customer, technician)
    url = f"{API}/requests/{job['id']}/quote"
    assert client.post(url, headers=technician, json={}).status_code == 422
    assert client.post(url, headers=technician, json={"amount": 1, "items": OFFER["items"]}).status_code == 422
    assert client.post(url, headers=technician, json={"items": [{"kind": "part", "label": "Fan", "amount": 5}]}).status_code == 422
    r = client.post(url, headers=technician, json={"items": OFFER["items"]})
    assert r.status_code == 200 and r.json()["quote"]["amount"] == 35000 and len(r.json()["quote"]["items"]) == 2
    assert r.json()["priceItems"] == []  # not agreed yet
    r = client.post(f"{url}/respond", headers=customer, json={"accept": True})
    assert r.json()["estimate"] == 35000 and [i["kind"] for i in r.json()["priceItems"]] == ["labour", "part"]
    # A single amount still works (the phone app sends that).
    assert client.post(url, headers=technician, json={"amount": 40000}).json()["quote"]["items"] == []


# ----------------------------------------------------------------- free second repairs


def test_technician_accepts_a_claim_and_repairs_again(client, customer, technician):
    rid = _completed(client, customer, technician)["id"]
    balance = client.get(f"{API}/technician/me/earnings", headers=technician).json()
    dispute = client.post(f"{API}/requests/{rid}/dispute", headers=customer, json=PROBLEM).json()
    assert dispute["dueAt"]
    outsider = login(client, ELENA)
    assert client.post(f"{API}/disputes/{dispute['id']}/accept", headers=outsider).status_code == 404
    r = client.post(f"{API}/disputes/{dispute['id']}/accept", headers=technician)
    assert r.status_code == 200 and r.json()["outcome"] == "redo" and r.json()["acceptedByTechnician"] is True
    assert client.post(f"{API}/disputes/{dispute['id']}/accept", headers=technician).status_code == 409
    # The device can be handed over again, and the money waits until the second repair is done.
    job = client.get(f"{API}/requests/{rid}", headers=customer).json()
    assert job["handover"]["next"] == "received" and job["handover"]["code"]
    r = client.post(f"{API}/requests/{rid}/handover", headers=technician, json={"code": job["handover"]["code"]})
    assert r.status_code == 200
    with SessionLocal() as db:
        db.execute(update(RepairRequest).where(RepairRequest.id == uuid.UUID(rid)).values(completed_at=utcnow() - timedelta(days=10)))
        db.commit()
    waiting = client.get(f"{API}/technician/me/earnings", headers=technician).json()
    assert waiting["availableBalance"] == balance["availableBalance"]
    assert client.post(f"{API}/disputes/{dispute['id']}/redone", headers=technician).json()["redoneAt"]
    assert client.post(f"{API}/disputes/{dispute['id']}/redone", headers=technician).status_code == 409
    assert client.get(f"{API}/technician/me/earnings", headers=technician).json()["availableBalance"] > waiting["availableBalance"]
    # Still broken? The customer can report it again.
    assert client.get(f"{API}/requests/{rid}", headers=customer).json()["canDispute"] is True


def test_money_problems_need_an_administrator(client, customer, technician):
    rid = _completed(client, customer, technician)["id"]
    dispute = client.post(f"{API}/requests/{rid}/dispute", headers=customer, json=PROBLEM | {"reason": "overcharged"}).json()
    assert client.post(f"{API}/disputes/{dispute['id']}/accept", headers=technician).status_code == 409


def test_late_claims_reach_administrators_once_per_deadline(client, customer, technician, admin):
    rid = _completed(client, customer, technician)["id"]
    dispute = client.post(f"{API}/requests/{rid}/dispute", headers=customer, json=PROBLEM).json()
    later = utcnow() + timedelta(hours=49)
    with SessionLocal() as db:
        escalate_late_claims(db, utcnow())
        assert db.get(Dispute, uuid.UUID(dispute["id"])).escalated_at is None
        assert escalate_late_claims(db, later) >= 1
        assert escalate_late_claims(db, later) == 0
    assert f"{dispute['code']} needs you" in _notes(client, admin)
    client.post(f"{API}/disputes/{dispute['id']}/accept", headers=technician)
    with SessionLocal() as db:
        assert escalate_late_claims(db, later) == 0  # the repair itself has a week
        assert escalate_late_claims(db, utcnow() + timedelta(days=8)) == 1


# ------------------------------------------------------------------------ proof of work


def test_work_sample_needs_the_customers_consent(client, customer, technician, admin):
    rid = _completed(client, customer, technician)["id"]
    url = f"{API}/requests/{rid}"
    for headers in (customer, technician):
        photos = client.post(f"{url}/photos", headers=headers, json={"image": PHOTO}).json()["photos"]
    body = {"beforePhotoId": photos[0]["id"], "afterPhotoId": photos[1]["id"], "caption": "New fan"}
    assert client.post(f"{url}/work-sample", headers=customer, json=body).status_code == 403
    assert client.post(f"{url}/work-sample", headers=technician, json=body | {"afterPhotoId": photos[0]["id"]}).status_code == 422
    assert client.post(f"{url}/work-sample", headers=technician, json=body).json()["workSample"]["status"] == "pending"

    def public():
        return [w["caption"] for w in client.get(f"{API}/technicians/marcus-vance").json()["workSamples"]]

    assert public() == []
    assert client.post(f"{url}/work-sample/answer", headers=technician, json={"agree": True}).status_code == 403
    assert client.post(f"{url}/work-sample/answer", headers=customer, json={"agree": True}).status_code == 200
    assert public() == ["New fan"]
    client.post(f"{url}/work-sample/answer", headers=customer, json={"agree": False})  # changed their mind
    assert public() == []
    assert client.delete(f"{url}/work-sample", headers=technician).status_code == 409  # can't ask again
    client.post(f"{url}/work-sample/answer", headers=customer, json={"agree": True})
    assert client.delete(f"{url}/work-sample", headers=admin).json()["workSample"]["status"] == "hidden"
    assert public() == [] and client.post(f"{url}/work-sample/answer", headers=customer, json={"agree": True}).status_code == 409


# ------------------------------------------------------------------- yearly verification


def test_verification_levels_reminder_and_expiry(client, technician, admin):
    me = client.get(f"{API}/technician/me", headers=technician).json()
    pid = me["profileId"]
    checks = [{"label": x, "passed": False} for x in ("Identity match", "Background check", "Certification verified")]
    with SessionLocal() as db:
        tech = db.get(TechnicianProfile, uuid.UUID(pid))
        tech.verification_checks = checks
        tech.latitude, tech.longitude = tech.latitude or -1.95, tech.longitude or 30.06
        tech.user.avatar_url = tech.user.avatar_url or "https://example.com/a.jpg"
        db.commit()
    decide = f"{API}/admin/verifications/{pid}"
    r = client.post(decide, headers=admin, json={"status": "verified", "checks": ["Background check"]})
    assert r.status_code == 422
    r = client.post(decide, headers=admin, json={"status": "verified", "checks": ["Identity match"]})
    assert r.status_code == 200 and r.json()["expiresAt"], r.text
    assert client.get(f"{API}/technicians/marcus-vance").json()["verifiedChecks"] == ["Identity match"]
    assert client.post(f"{API}/technician/me/verification/renew", headers=technician).status_code == 409  # too early

    now = utcnow()
    with SessionLocal() as db:
        assert renew_verifications(db, now) == 0
        db.execute(
            update(TechnicianProfile).where(TechnicianProfile.id == uuid.UUID(pid)).values(verification_expires_at=now + timedelta(days=20))
        )
        db.commit()
        assert renew_verifications(db, now) == 1
        assert renew_verifications(db, now) == 0  # reminded once
    assert client.post(f"{API}/technician/me/verification/renew", headers=technician).json()["canRenew"] is False
    queue = client.get(f"{API}/admin/verifications", headers=admin).json()
    assert any(v["id"] == pid and v["renewalRequestedAt"] for v in queue)
    r = client.post(decide, headers=admin, json={"status": "verified"})
    assert r.json()["renewalRequestedAt"] is None and all(c["passed"] for c in r.json()["checks"])

    with SessionLocal() as db:
        assert renew_verifications(db, now + timedelta(days=366)) == 1
        tech = db.get(TechnicianProfile, uuid.UUID(pid))
        assert tech.verification_status == "pending"
    public = client.get(f"{API}/technicians/marcus-vance").json()
    assert public["verified"] is False and public["verifiedChecks"] == []
    assert client.post(decide, headers=admin, json={"status": "verified"}).status_code == 200


# --------------------------------------------------------------------- devices, businesses


def _signup(client, name: str, **extra) -> tuple[dict, str]:
    email = f"{uuid.uuid4().hex[:10]}@example.com"
    r = client.post(f"{API}/auth/register", json={"fullName": name, "email": email, "password": "a-long-password-1", **extra})
    assert r.status_code == 201, r.text
    headers = {"Authorization": f"Bearer {r.json()['accessToken']}"}
    assert client.post(f"{API}/auth/email/verify", headers=headers, json={"code": r.json()["devCode"]}).status_code == 200
    return headers, email


def test_device_history(client, customer, technician):
    old = _completed(client, customer, technician)
    r = client.post(f"{API}/devices", headers=customer, json={"name": "My Framework", "serial": "SN-1", "requestId": old["id"]})
    assert r.status_code == 201, r.text
    device = r.json()
    assert device["repairs"] == 1 and device["history"][0]["code"] == old["code"] and device["warrantyUntil"]
    assert client.post(f"{API}/devices", headers=customer, json={"name": "Again", "requestId": old["id"]}).status_code == 409
    rid = _new_request(client, customer, deviceId=device["id"]).json()["id"]
    assert len(client.get(f"{API}/devices/{device['id']}", headers=customer).json()["history"]) == 2
    outsider = login(client, MAYA)
    assert client.get(f"{API}/devices/{device['id']}", headers=outsider).status_code == 404
    assert _new_request(client, outsider, deviceId=device["id"]).status_code == 404
    assert client.patch(f"{API}/devices/{device['id']}", headers=customer, json={"notes": "Blue"}).json()["notes"] == "Blue"
    assert client.get(f"{API}/requests/{rid}", headers=technician).json()["deviceId"] is None
    assert client.delete(f"{API}/devices/{device['id']}", headers=customer).status_code == 200
    assert client.get(f"{API}/requests/{rid}", headers=customer).json()["deviceId"] is None


def test_business_account(client, technician):
    owner, _ = _signup(client, "Olive Owner")
    staff, staff_email = _signup(client, "Sam Staff")
    stranger, _ = _signup(client, "Stan Stranger")
    assert client.post(f"{API}/business", headers=owner, json={"name": "Green School", "tin": "12"}).status_code == 422
    r = client.post(f"{API}/business", headers=owner, json={"name": "Green School", "tin": "123456789"})
    assert r.status_code == 201 and r.json()["business"]["role"] == "owner", r.text
    assert client.post(f"{API}/business", headers=owner, json={"name": "Second"}).status_code == 409
    client.post(f"{API}/business/invites", headers=owner, json={"email": staff_email})
    invite = client.get(f"{API}/business", headers=staff).json()["received"][0]
    assert client.post(f"{API}/business/invites/{invite['id']}/accept", headers=stranger).status_code == 404
    r = client.post(f"{API}/business/invites/{invite['id']}/accept", headers=staff)
    assert r.json()["business"]["role"] == "staff" and r.json()["business"]["members"] == []  # staff don't see the list

    shared = client.post(f"{API}/devices", headers=owner, json={"name": "Projector", "forBusiness": True}).json()
    assert [d["name"] for d in client.get(f"{API}/devices", headers=staff).json()] == ["Projector"]
    assert client.patch(f"{API}/devices/{shared['id']}", headers=staff, json={"name": "X"}).status_code == 403
    assert _new_request(client, stranger, forBusiness=True).status_code == 422

    job = _new_request(client, staff, deviceId=shared["id"]).json()
    assert job["forBusiness"] is True
    for step in ("accepted", "in_progress", "completed"):
        client.post(f"{API}/requests/{job['id']}/status", headers=technician, json={"status": step})
    private = _completed(client, staff, technician)
    month = (utcnow() + timedelta(hours=2)).strftime("%Y-%m")
    s = client.get(f"{API}/business/statements/{month}", headers=owner).json()
    assert [line["code"] for line in s["lines"]] == [job["code"]] and s["lines"][0]["requestedBy"] == "Sam Staff"
    assert s["total"] == s["lines"][0]["amount"] and s["tin"] == "123456789"
    assert client.get(f"{API}/business/statements/{month}", headers=staff).status_code == 403
    assert client.get(f"{API}/business/statements/2026-13", headers=owner).status_code == 422
    # The owner reads business receipts, but not the staff member's private repairs or the repair itself.
    r = client.get(f"{API}/requests/{job['id']}/receipt", headers=owner)
    assert r.status_code == 200 and r.json()["businessNameBilled"] == "Green School"
    assert client.get(f"{API}/requests/{private['id']}/receipt", headers=owner).status_code == 404
    assert client.get(f"{API}/requests/{job['id']}", headers=owner).status_code == 404

    # The owner has to close the business before deleting their account.
    delete = client.post(f"{API}/users/me/delete", headers=owner, json={"password": "a-long-password-1"})
    assert delete.status_code == 400, delete.text
    people = client.get(f"{API}/business", headers=owner).json()["business"]["members"]
    sam = next(p for p in people if p["role"] == "staff")
    olive = next(p for p in people if p["role"] == "owner")
    assert client.delete(f"{API}/business/members/{olive['userId']}", headers=staff).status_code == 403
    assert client.delete(f"{API}/business/members/{olive['userId']}", headers=owner).status_code == 409
    assert len(client.delete(f"{API}/business/members/{sam['userId']}", headers=owner).json()["business"]["members"]) == 1
    assert client.get(f"{API}/devices", headers=staff).json() == []
    assert client.delete(f"{API}/business", headers=owner).status_code == 200
    assert client.get(f"{API}/business", headers=owner).json()["business"] is None
    assert client.post(f"{API}/users/me/delete", headers=owner, json={"password": "a-long-password-1"}).status_code == 200


# --------------------------------------------------------------------------- referrals


@pytest.fixture
def reward(monkeypatch):
    monkeypatch.setattr(get_settings(), "referral_reward_rwf", 2000)


def test_referral_reward(client, technician, admin, reward):
    host, _ = _signup(client, "Hana Host")
    code = client.post(f"{API}/referrals/code", headers=host).json()["code"]
    assert client.post(f"{API}/referrals/code", headers=host).json()["code"] == code
    guest, _ = _signup(client, "Gus Guest", referralCode=code.lower())
    _signup(client, "Nora Nocode", referralCode="NOPE1234")  # a wrong code doesn't block signing up
    assert [g["status"] for g in client.get(f"{API}/referrals", headers=host).json()["guests"]] == ["joined"]
    for _ in range(2):  # only the first repair counts
        rid = _completed(client, guest, technician)["id"]
        assert client.post(f"{API}/requests/{rid}/confirm", headers=guest).status_code == 200
    assert client.get(f"{API}/referrals", headers=host).json()["guests"][0]["status"] == "checking"
    assert client.get(f"{API}/admin/referral-rewards", headers=host).status_code == 403
    rows = [r for r in client.get(f"{API}/admin/referral-rewards", headers=admin).json() if r["guestName"] == "Gus Guest"]
    assert len(rows) == 1 and rows[0]["amount"] == 2000 and rows[0]["requestCode"]
    url = f"{API}/admin/referral-rewards/{rows[0]['id']}"
    assert client.post(url, headers=admin, json={"status": "sent"}).status_code == 422
    assert client.post(url, headers=admin, json={"status": "sent", "reference": "MP123"}).json()["status"] == "sent"
    assert client.post(url, headers=admin, json={"status": "sent", "reference": "MP123"}).status_code == 409
    mine = client.get(f"{API}/referrals", headers=host).json()
    assert mine["earned"] == 2000 and mine["guests"][0]["status"] == "rewarded"


def test_no_reward_for_hiring_the_person_you_invited_or_when_off(client, customer, technician, reward, monkeypatch):
    with SessionLocal() as db:
        marcus = db.scalar(select(User).where(User.email == "marcus.vance@demo.koresha"))
        jordan = db.scalar(select(User).where(User.email == "jordan.ellis@demo.koresha"))
        marcus.referred_by_id = jordan.id
        db.commit()
    rid = _completed(client, customer, technician)["id"]
    client.post(f"{API}/requests/{rid}/confirm", headers=customer)
    assert client.get(f"{API}/referrals", headers=customer).json()["guests"][0]["status"] == "joined"
    monkeypatch.setattr(get_settings(), "referral_reward_rwf", 0)
    outsider = login(client, MAYA)
    rid = _completed(client, outsider, technician)["id"]
    client.post(f"{API}/requests/{rid}/confirm", headers=outsider)
    assert client.get(f"{API}/referrals", headers=customer).json()["guests"][0]["status"] == "joined"


def test_deleting_an_account_removes_posts_and_devices(client, technician):
    person, _ = _signup(client, "Dan Delete")
    device = client.post(f"{API}/devices", headers=person, json={"name": "Phone"}).json()
    post = _post(client, person, deviceId=device["id"]).json()
    client.put(f"{API}/job-posts/{post['id']}/offer", headers=technician, json=OFFER)
    r = client.post(f"{API}/users/me/delete", headers=person, json={"password": "a-long-password-1"})
    assert r.status_code == 200, r.text
    assert client.get(f"{API}/job-posts/{post['id']}", headers=technician).status_code == 404
    with SessionLocal() as db:
        assert db.get(JobPost, uuid.UUID(post["id"])) is None
