from datetime import UTC, datetime, timedelta

from conftest import API, login


def _new_request(client, headers, **overrides):
    payload = {
        "technicianId": "marcus-vance",
        "serviceName": "Full Laptop Diagnostic",
        "device": "Framework 13",
        "issue": "Fans spin but there is no display output.",
        "serviceMode": "In-shop",
        "contactName": "Jordan Ellis",
        "contact": "jordan.ellis@demo.koresha",
        "preferredAt": (datetime.now(UTC) + timedelta(days=2)).isoformat(),
    }
    payload.update(overrides)
    return client.post(f"{API}/requests", headers=headers, json=payload)


def test_role_permissions(client, customer, technician, admin):
    assert client.get(f"{API}/admin/stats", headers=customer).status_code == 403
    assert client.get(f"{API}/admin/stats", headers=technician).status_code == 403
    assert client.get(f"{API}/technician/me", headers=customer).status_code == 403
    assert client.get(f"{API}/saved-technicians", headers=technician).status_code == 403
    assert _new_request(client, technician).status_code == 403
    assert client.get(f"{API}/admin/stats", headers=admin).status_code == 200
    assert client.get(f"{API}/requests").status_code == 401


def test_full_repair_lifecycle(client, customer, technician):
    r = _new_request(client, customer)
    assert r.status_code == 201, r.text
    req = r.json()
    assert req["code"].startswith("REQ-") and req["estimate"] == 63_000 and req["status"] == "pending"
    rid = req["id"]

    jobs = client.get(f"{API}/requests", headers=technician, params={"status": "pending"}).json()
    job = next(j for j in jobs if j["id"] == rid)
    assert job["contact"] is None  # contact details hidden until accepted

    assert client.post(f"{API}/requests/{rid}/status", headers=technician, json={"status": "completed"}).status_code == 409
    assert client.post(f"{API}/requests/{rid}/status", headers=customer, json={"status": "accepted"}).status_code == 409
    r = client.post(f"{API}/requests/{rid}/status", headers=technician, json={"status": "accepted", "estimate": 60})
    assert r.json()["status"] == "accepted" and r.json()["contact"] and r.json()["estimate"] == 60

    r = client.post(f"{API}/requests/{rid}/updates", headers=technician, json={"text": "Display cable reseated.", "step": 3})
    assert r.json()["status"] == "in_progress" and r.json()["step"] == 3
    assert client.post(f"{API}/requests/{rid}/updates", headers=customer, json={"text": "hello"}).status_code == 403

    assert client.post(f"{API}/requests/{rid}/review", headers=customer, json={"rating": 5, "comment": "Too early!!"}).status_code == 409
    r = client.post(f"{API}/requests/{rid}/status", headers=technician, json={"status": "completed"})
    assert r.json()["step"] == 5

    before = client.get(f"{API}/technicians/marcus-vance").json()["reviewCount"]
    r = client.post(f"{API}/requests/{rid}/review", headers=customer, json={"rating": 4, "comment": "Quick and clear diagnosis."})
    assert r.status_code == 201
    assert (
        client.post(f"{API}/requests/{rid}/review", headers=customer, json={"rating": 4, "comment": "Again and again"}).status_code == 409
    )
    assert client.get(f"{API}/technicians/marcus-vance").json()["reviewCount"] == before + 1

    titles = [n["title"] for n in client.get(f"{API}/notifications", headers=technician).json()]
    assert "New 4-star review" in titles


def test_customer_cancel_and_privacy(client, customer):
    rid = _new_request(client, customer).json()["id"]
    other = login(client, "maya.lin@demo.koresha")
    assert client.get(f"{API}/requests/{rid}", headers=other).status_code == 404
    r = client.post(f"{API}/requests/{rid}/status", headers=customer, json={"status": "cancelled"})
    assert r.json()["status"] == "cancelled"
    assert client.post(f"{API}/requests/{rid}/status", headers=customer, json={"status": "cancelled"}).status_code == 409


def test_request_validation(client, customer):
    assert _new_request(client, customer, issue="short").status_code == 422
    assert _new_request(client, customer, serviceMode="On-site").status_code == 422  # Marcus doesn't do on-site
    assert _new_request(client, customer, technicianId="ghost").status_code == 404
    past = (datetime.now(UTC) - timedelta(days=1)).isoformat()
    assert _new_request(client, customer, preferredAt=past).status_code == 422


def test_appointments_conflicts_and_changes(client, customer, technician):
    rid = _new_request(client, customer).json()["id"]
    when = (datetime.now(UTC) + timedelta(days=9)).replace(hour=10, minute=0, second=0, microsecond=0)
    body = {"title": "Drop-off", "startsAt": when.isoformat(), "durationMinutes": 60}
    assert client.post(f"{API}/requests/{rid}/appointments", headers=customer, json=body).status_code == 409  # not accepted yet
    client.post(f"{API}/requests/{rid}/status", headers=technician, json={"status": "accepted"})
    r = client.post(f"{API}/requests/{rid}/appointments", headers=customer, json=body)
    assert r.status_code == 201, r.text
    appt = r.json()
    assert appt["withName"] == "Marcus Vance"
    clash = {**body, "startsAt": (when + timedelta(minutes=30)).isoformat()}
    assert client.post(f"{API}/requests/{rid}/appointments", headers=customer, json=clash).status_code == 409

    later = (when + timedelta(hours=3)).isoformat()
    r = client.patch(f"{API}/appointments/{appt['id']}", headers=customer, json={"startsAt": later})
    assert r.status_code == 200
    assert client.patch(f"{API}/appointments/{appt['id']}", headers=customer, json={"status": "completed"}).status_code == 403
    assert client.patch(f"{API}/appointments/{appt['id']}", headers=customer, json={"status": "cancelled"}).json()["status"] == "cancelled"


def test_messaging(client, customer, technician):
    convs = client.get(f"{API}/conversations", headers=customer).json()
    marcus = next(c for c in convs if c["requestCode"] == "REQ-2048")
    assert marcus["unread"] == 2
    msgs = client.get(f"{API}/conversations/{marcus['id']}/messages", headers=customer).json()
    assert msgs[-1]["mine"] is False
    assert next(c for c in client.get(f"{API}/conversations", headers=customer).json() if c["id"] == marcus["id"])["unread"] == 0

    r = client.post(f"{API}/conversations/{marcus['id']}/messages", headers=customer, json={"body": "See you Saturday!"})
    assert r.status_code == 201 and r.json()["mine"]
    tech_view = next(c for c in client.get(f"{API}/conversations", headers=technician).json() if c["id"] == marcus["id"])
    assert tech_view["unread"] >= 1 and tech_view["lastMessage"] == "See you Saturday!"

    outsider = login(client, "maya.lin@demo.koresha")
    assert client.get(f"{API}/conversations/{marcus['id']}/messages", headers=outsider).status_code == 404
    r = client.post(f"{API}/conversations", headers=outsider, json={"technicianId": "kenji-sato"})
    assert r.status_code == 200 and r.json()["name"] == "Kenji Sato"


def test_notifications_and_saved(client, customer):
    notes = client.get(f"{API}/notifications", headers=customer).json()
    assert client.post(f"{API}/notifications/{notes[0]['id']}/read", headers=customer).status_code == 200
    client.post(f"{API}/notifications/read-all", headers=customer)
    assert not any(n["unread"] for n in client.get(f"{API}/notifications", headers=customer).json())

    assert client.put(f"{API}/saved-technicians/kenji-sato", headers=customer).status_code == 200
    assert client.put(f"{API}/saved-technicians/kenji-sato", headers=customer).status_code == 200  # idempotent
    assert "kenji-sato" in [t["id"] for t in client.get(f"{API}/saved-technicians", headers=customer).json()]
    client.delete(f"{API}/saved-technicians/kenji-sato", headers=customer)
    assert "kenji-sato" not in [t["id"] for t in client.get(f"{API}/saved-technicians", headers=customer).json()]


def test_technician_workspace(client, technician):
    me = client.get(f"{API}/technician/me", headers=technician).json()
    assert me["id"] == "marcus-vance" and me["verificationStatus"] == "verified"
    r = client.post(
        f"{API}/technician/me/services", headers=technician, json={"name": "Keyboard swap", "price": 99_000, "duration": "2 hours"}
    )
    svc = next(s for s in r.json()["services"] if s["name"] == "Keyboard swap")
    r = client.put(
        f"{API}/technician/me/services/{svc['id']}",
        headers=technician,
        json={"name": "Keyboard swap", "price": 89_000, "duration": "90 mins"},
    )
    assert next(s for s in r.json()["services"] if s["id"] == svc["id"])["priceLabel"] == "RWF 89,000"
    r = client.delete(f"{API}/technician/me/services/{svc['id']}", headers=technician)
    assert svc["id"] not in [s["id"] for s in r.json()["services"]]

    r = client.patch(f"{API}/technician/me", headers=technician, json={"availableToday": False, "skills": ["Micro-soldering", " "]})
    assert r.json()["availableToday"] is False and r.json()["skills"] == ["Micro-soldering"]

    earnings = client.get(f"{API}/technician/me/earnings", headers=technician).json()
    assert len(earnings["monthly"]) == 6 and len(earnings["weekly"]) == 7
    too_much = earnings["availableBalance"] + 1
    assert client.post(f"{API}/technician/me/payouts", headers=technician, json={"amount": too_much}).status_code == 422
    assert client.post(f"{API}/technician/me/payouts", headers=technician, json={"amount": 500}).status_code == 422  # below RWF 1,000
    r = client.post(f"{API}/technician/me/payouts", headers=technician, json={"amount": 50_000})
    assert r.status_code == 201 and r.json()["availableBalance"] == round(earnings["availableBalance"] - 50_000, 2)

    reviews = client.get(f"{API}/reviews/mine", headers=technician).json()
    target = next(rv for rv in reviews if not rv["reply"])
    r = client.post(f"{API}/reviews/{target['id']}/reply", headers=technician, json={"reply": "Thank you!"})
    assert r.json()["reply"] == "Thank you!"


def test_admin_controls(client, admin):
    users = client.get(f"{API}/admin/users", headers=admin, params={"q": "maya"}).json()["items"]
    maya = users[0]
    maya_headers = login(client, "maya.lin@demo.koresha")
    r = client.patch(f"{API}/admin/users/{maya['id']}/status", headers=admin, json={"status": "suspended", "reason": "Test suspension"})
    assert r.status_code == 200
    assert client.get(f"{API}/auth/me", headers=maya_headers).status_code in (401, 403)
    assert client.post(f"{API}/auth/login", json={"email": "maya.lin@demo.koresha", "password": "Koresha#2026"}).status_code == 403
    client.patch(f"{API}/admin/users/{maya['id']}/status", headers=admin, json={"status": "active", "reason": "Restored"})
    login(client, "maya.lin@demo.koresha")

    queue = client.get(f"{API}/admin/verifications", headers=admin).json()
    noah = next(v for v in queue if v["name"] == "Noah Alvarez")
    r = client.post(f"{API}/admin/verifications/{noah['id']}", headers=admin, json={"status": "verified"})
    assert r.json()["status"] == "verified" and all(c["passed"] for c in r.json()["checks"])

    items = client.get(f"{API}/admin/moderation", headers=admin).json()
    spam = next(i for i in items if i["kind"] == "review" and "cheap-screens" in i["excerpt"])
    assert client.post(f"{API}/admin/moderation/{spam['id']}", headers=admin, json={"action": "resolve"}).status_code == 422
    assert client.post(f"{API}/admin/moderation/{spam['id']}", headers=admin, json={"action": "hide"}).status_code == 200
    report = next(i for i in client.get(f"{API}/admin/moderation", headers=admin).json() if i["kind"] == "report")
    assert client.post(f"{API}/admin/moderation/{report['id']}", headers=admin, json={"action": "dismiss"}).status_code == 200
    remaining = [i["id"] for i in client.get(f"{API}/admin/moderation", headers=admin).json()]
    assert spam["id"] not in remaining and report["id"] not in remaining

    activity = client.get(f"{API}/admin/activity", headers=admin).json()
    assert any(a["action"] == "verification.verified" for a in activity)
    reqs = client.get(f"{API}/admin/requests", headers=admin, params={"status": "pending"}).json()
    assert reqs["total"] >= 1 and all(r["status"] == "pending" for r in reqs["items"])
