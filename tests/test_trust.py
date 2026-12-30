"""Features that let people trust Koresha: safer sign-in and payouts, honest reviews, scam warnings."""

import time
import uuid
from datetime import timedelta

import pytest
from conftest import API, CUSTOMER, TECHNICIAN
from sqlalchemy import select
from test_workflows import _new_request

from app.core.config import get_settings
from app.core.db import SessionLocal
from app.core.security import utcnow
from app.models import Notification, Review, TechnicianProfile, User
from app.seed import DEMO_PASSWORD
from app.services import two_factor
from app.services.scams import warning_for


def _user(db, email) -> User:
    return db.scalar(select(User).where(User.email == email))


def _code(email, ahead=0) -> str:
    with SessionLocal() as db:
        return two_factor.current_code(_user(db, email), time.time() + ahead * two_factor.STEP)


def _sign_in(client, email, code=None, **headers):
    body = {"email": email, "password": DEMO_PASSWORD, **({"code": code} if code else {})}
    return client.post(f"{API}/auth/login", json=body, headers=headers)


@pytest.fixture
def protected(client, customer):
    """The demo customer with two-factor sign-in on; yields their recovery codes."""
    assert client.post(f"{API}/auth/two-factor/setup", headers=customer, json={"password": "wrong"}).status_code == 400
    setup = client.post(f"{API}/auth/two-factor/setup", headers=customer, json={"password": DEMO_PASSWORD}).json()
    assert setup["qrCode"].startswith("data:image/svg+xml") and len(setup["key"]) == 32
    assert _sign_in(client, CUSTOMER).status_code == 200  # not on until a code is confirmed
    assert client.post(f"{API}/auth/two-factor/enable", headers=customer, json={"code": "000000"}).status_code in (400,)
    r = client.post(f"{API}/auth/two-factor/enable", headers=customer, json={"code": _code(CUSTOMER, -1)})
    assert r.status_code == 200, r.text
    yield r.json()["recoveryCodes"]
    with SessionLocal() as db:
        two_factor.turn_off(_user(db, CUSTOMER))
        db.commit()


def test_codes_match_the_standard():
    # RFC 6238, appendix B (SHA-1), last six digits
    key = b"12345678901234567890"
    for at, expected in ((59, "287082"), (1111111109, "081804"), (1234567890, "005924"), (20000000000, "353130")):
        assert two_factor.totp(key, at // 30) == expected


def test_two_factor_sign_in(client, customer, protected):
    assert client.get(f"{API}/auth/me", headers=customer).json()["twoFactorEnabled"] is True
    asked = _sign_in(client, CUSTOMER)
    assert asked.status_code == 401 and asked.json()["error"]["details"][0]["field"] == "code"
    # A wrong password never reveals that a code is needed.
    wrong = client.post(f"{API}/auth/login", json={"email": CUSTOMER, "password": "nope"})
    assert wrong.status_code == 401 and "details" not in wrong.json()["error"]

    code = _code(CUSTOMER)
    assert _sign_in(client, CUSTOMER, code).status_code == 200
    assert _sign_in(client, CUSTOMER, code).status_code == 401  # each code works once
    spare = protected[0]
    assert len(protected) == 10
    assert _sign_in(client, CUSTOMER, spare.upper()).status_code == 200
    assert _sign_in(client, CUSTOMER, spare).status_code == 401

    off = {"password": DEMO_PASSWORD, "code": "123456"}
    assert client.post(f"{API}/auth/two-factor/disable", headers=customer, json=off).status_code == 400
    off["code"] = protected[1]
    assert client.post(f"{API}/auth/two-factor/disable", headers=customer, json=off).status_code == 200
    assert _sign_in(client, CUSTOMER).status_code == 200


def test_secrets_are_not_stored(protected):
    with SessionLocal() as db:
        user = _user(db, CUSTOMER)
        assert not set(protected) & set(user.recovery_codes)
        assert len(user.recovery_codes) == 10


def test_support_can_turn_it_off_for_someone_locked_out(client, admin, technician, protected):
    with SessionLocal() as db:
        uid = str(_user(db, CUSTOMER).id)
    assert client.post(f"{API}/admin/users/{uid}/two-factor/off", headers=technician).status_code == 403
    assert client.post(f"{API}/admin/users/{uid}/two-factor/off", headers=admin).status_code == 200
    assert _sign_in(client, CUSTOMER).status_code == 200


def test_admin_tools_can_require_two_factor(client, admin, monkeypatch):
    monkeypatch.setattr(get_settings(), "require_admin_two_factor", True)
    assert client.get(f"{API}/admin/stats", headers=admin).status_code == 403
    assert client.get(f"{API}/auth/me", headers=admin).status_code == 200  # can still reach Settings


def test_new_devices_are_reported(client):
    def alerts():
        with SessionLocal() as db:
            mine = Notification.user_id == _user(db, CUSTOMER).id
            return len(db.scalars(select(Notification.id).where(mine, Notification.title == "New sign-in to your account")).all())

    chrome, firefox = "Mozilla/5.0 (Windows NT 10.0) Chrome/140", "Mozilla/5.0 (X11; Linux) Firefox/140"
    _sign_in(client, CUSTOMER, **{"User-Agent": chrome})
    before = alerts()
    _sign_in(client, CUSTOMER, **{"User-Agent": chrome.replace("140", "141")})  # a browser update isn't a new device
    assert alerts() == before
    _sign_in(client, CUSTOMER, **{"User-Agent": firefox})
    assert alerts() == before + 1


def test_withdrawals_pause_after_the_payout_account_changes(client, technician, monkeypatch):
    monkeypatch.setattr(get_settings(), "payout_change_hold_hours", 24)

    def save(label):
        return client.put(f"{API}/technician/me/payout-method", headers=technician, json={"label": label})

    save("MTN MoMo · 0788 000 001")
    save("MTN MoMo · 0788 000 002")
    assert client.get(f"{API}/technician/me/earnings", headers=technician).json()["withdrawalsPausedUntil"]
    r = client.post(f"{API}/technician/me/payouts", headers=technician, json={"amount": 1000})
    assert r.status_code == 409 and "paused" in r.json()["error"]["message"]
    with SessionLocal() as db:
        tech = _user(db, TECHNICIAN).technician
        tech.payout_method_changed_at = utcnow() - timedelta(hours=25)
        db.commit()
    assert client.post(f"{API}/technician/me/payouts", headers=technician, json={"amount": 1000}).status_code == 201


def test_cash_jobs_cannot_be_withdrawn_by_default(client, technician, monkeypatch):
    monkeypatch.setattr(get_settings(), "cash_jobs_withdrawable", False)
    earnings = client.get(f"{API}/technician/me/earnings", headers=technician).json()
    assert earnings["availableBalance"] == 0 and earnings["lifetimeEarnings"] > 0
    assert type(get_settings()).model_fields["cash_jobs_withdrawable"].default is False


def _finished(client, customer, technician) -> str:
    rid = _new_request(client, customer).json()["id"]
    for step in ("accepted", "in_progress", "completed"):
        r = client.post(f"{API}/requests/{rid}/status", headers=technician, json={"status": step})
        assert r.status_code == 200, r.text
    return rid


def test_fake_looking_reviews_wait_for_an_administrator(client, customer, technician, admin):
    slug = "marcus-vance"

    def public():
        t = client.get(f"{API}/technicians/{slug}").json()
        return t["reviewCount"], [r["comment"] for r in t["reviews"]]

    text = {"rating": 5, "comment": "Simply the best technician in the whole of Kigali"}
    count, _ = public()
    with SessionLocal() as db:
        same_phone = _user(db, TECHNICIAN).phone
        me = _user(db, CUSTOMER)
        real, me.phone = me.phone, same_phone or "+250 788 123 456"
        _user(db, TECHNICIAN).phone = me.phone
        db.commit()
    rid = _finished(client, customer, technician)
    assert client.post(f"{API}/requests/{rid}/review", headers=customer, json=text).status_code == 201
    assert public()[0] == count and text["comment"] not in public()[1]
    mine = client.get(f"{API}/technician/me/reviews", headers=technician)
    assert mine.status_code != 200 or text["comment"] not in mine.text

    item = next(i for i in client.get(f"{API}/admin/moderation", headers=admin).json() if i["excerpt"] == text["comment"])
    assert "same phone number" in item["reason"]
    assert client.post(f"{API}/admin/moderation/{item['id']}", headers=admin, json={"action": "approve"}).status_code == 200
    assert public()[0] == count + 1 and text["comment"] in public()[1]
    with SessionLocal() as db:
        _user(db, CUSTOMER).phone = real
        db.commit()


def test_ordinary_reviews_are_published_at_once(client, customer, technician):
    rid = _finished(client, customer, technician)
    client.post(f"{API}/requests/{rid}/review", headers=customer, json={"rating": 4, "comment": "Good and quick repair"})
    with SessionLocal() as db:
        assert db.scalar(select(Review.held).where(Review.request_id == uuid.UUID(rid))) is False


def test_trust_level_explains_itself(client):
    trust = client.get(f"{API}/technicians/marcus-vance").json()["trust"]
    assert trust["level"] in ("trusted", "highly_trusted")
    assert [f["key"] for f in trust["facts"]] == ["identity", "repairs", "reviews", "reliability", "answers"]
    with SessionLocal() as db:
        tech = db.scalar(select(TechnicianProfile).where(TechnicianProfile.slug == "marcus-vance"))
        old, tech.verification_status = tech.verification_status, "pending"
        db.commit()
        assert client.get(f"{API}/technicians/marcus-vance").json()["trust"]["level"] == "unverified"
        tech.verification_status = old
        db.commit()


@pytest.mark.parametrize(
    ("body", "warned"),
    [
        ("Send me your MoMo PIN so I can confirm the payment", True),
        ("What is the PIN of your mobile money?", True),
        ("Mpa umubare w'ibanga wawe", True),
        ("Give me the OTP you just received", True),
        ("Please send 20,000 first, then I will come", True),
        ("Ohereza amafaranga mbere", True),
        ("Envoyez l'argent d'abord", True),
        ("The charging pin is bent, I will replace it", False),
        ("What is the PIN to unlock the phone? I need to test the screen", False),
        ("You can pay with my MoMo code 123456 after the repair", False),
        ("I will arrive at 10:00 tomorrow", False),
    ],
)
def test_scam_warnings(body, warned):
    assert (warning_for(body) is not None) is warned


def test_only_the_receiver_sees_the_warning(client, customer, technician):
    conv = client.post(f"{API}/conversations", headers=customer, json={"technicianId": "marcus-vance"}).json()["id"]
    sent = client.post(f"{API}/conversations/{conv}/messages", headers=technician, json={"body": "Send me your MoMo PIN please"})
    assert sent.status_code == 201, sent.text
    for who, expected in ((customer, True), (technician, False)):
        last = client.get(f"{API}/conversations/{conv}/messages", headers=who).json()[-1]
        assert bool(last["warning"]) is expected
