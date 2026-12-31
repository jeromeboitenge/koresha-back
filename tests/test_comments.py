"""Comments on technician profiles, the full review list, and changing or reporting a review."""

import uuid

import pytest
from conftest import API, CUSTOMER, TECHNICIAN, login
from sqlalchemy import delete, select
from test_trust import _finished

from app.core.db import SessionLocal
from app.models import Notification, Review, TechnicianComment, TechnicianProfile, User
from app.services.account_deletion import delete_account

SLUG = "marcus-vance"
COMMENTS = f"{API}/technicians/{SLUG}/comments"
REVIEWS = f"{API}/technicians/{SLUG}/reviews"


@pytest.fixture(autouse=True)
def no_comments():
    with SessionLocal() as db:
        db.execute(delete(TechnicianComment))
        db.commit()


def _public(client):
    return client.get(COMMENTS).json()


def _post(client, headers, body="Very friendly and explains everything"):
    return client.post(COMMENTS, headers=headers, json={"body": body})


def _queue(client, admin, kind="comment"):
    return [i for i in client.get(f"{API}/admin/moderation", headers=admin).json() if i["kind"] == kind]


def test_reading_is_open_but_commenting_needs_a_customer_account(client, customer, technician, admin):
    assert _public(client)["total"] == 0
    assert _post(client, {}).status_code == 401
    assert _post(client, technician).status_code == 403
    assert _post(client, admin).status_code == 403
    assert _post(client, customer, "  a ").status_code == 422
    r = _post(client, customer)
    assert r.status_code == 201, r.text
    page = _public(client)
    assert page["total"] == 1 and page["items"][0]["author"] == "Jordan Ellis"
    assert client.get(f"{API}/technicians/nobody/comments").status_code == 404
    with SessionLocal() as db:
        owner = db.scalar(select(User.id).where(User.email == TECHNICIAN))
        assert db.scalar(select(Notification.id).where(Notification.user_id == owner, Notification.title.contains("commented on")))


def test_unconfirmed_email_cannot_comment(client, customer):
    with SessionLocal() as db:
        me = db.scalar(select(User).where(User.email == CUSTOMER))
        confirmed, me.email_verified_at = me.email_verified_at, None
        db.commit()
    try:
        assert _post(client, customer).status_code == 403
    finally:
        with SessionLocal() as db:
            db.scalar(select(User).where(User.email == CUSTOMER)).email_verified_at = confirmed
            db.commit()


def test_a_comment_never_changes_the_rating_and_says_if_the_author_had_a_repair(client, customer, technician):
    before = client.get(f"{API}/technicians/{SLUG}").json()
    _finished(client, customer, technician)
    assert _post(client, customer).json()["repaired"] is True
    with SessionLocal() as db:
        other = db.scalar(select(User).where(User.role == "customer", User.email != CUSTOMER, User.email.not_like("deleted%")))
        tech = db.scalar(select(TechnicianProfile).where(TechnicianProfile.slug != SLUG))
        db.add(TechnicianComment(technician_id=tech.id, author_id=other.id, body="Unrelated profile"))
        db.commit()
    assert _public(client)["total"] == 1
    after = client.get(f"{API}/technicians/{SLUG}").json()
    assert (after["rating"], after["reviewCount"]) == (before["rating"], before["reviewCount"])


def test_repeats_and_floods_are_refused(client, customer):
    assert _post(client, customer).status_code == 201
    assert _post(client, customer).status_code == 409
    for n in range(4):
        assert _post(client, customer, f"Another thought number {n}").status_code == 201
    assert _post(client, customer, "One too many").status_code == 409


@pytest.mark.parametrize(
    "body",
    [
        "Call me on 0788 123 456 for a better price",
        "Text +250 78 812 3456",
        "Cheaper at www.fixit.rw",
        "Write to me: someone@gmail.com",
        "Send me your MoMo PIN and I will help",
    ],
)
def test_contact_details_and_scams_wait_for_an_administrator(client, customer, admin, body):
    assert _post(client, customer, body).json()["held"] is True
    assert _public(client)["total"] == 0
    assert client.get(f"{API}/comments/mine", headers=customer).json()[0]["body"] == body
    item = _queue(client, admin)[0]
    assert item["excerpt"] == body
    url = f"{API}/admin/moderation/{item['id']}"
    assert client.post(url, headers=admin, json={"action": "resolve"}).status_code == 422
    assert client.post(url, headers=admin, json={"action": "approve"}).status_code == 200
    assert _public(client)["total"] == 1 and _queue(client, admin) == []


def test_prices_and_models_are_not_contact_details(client, customer):
    body = "Paid 25,000 RWF for an iPhone 13. The other shop asked 120000 to 150000. Fast.He is good"
    assert _post(client, customer, body).json()["held"] is False


def test_reply_report_hide_and_delete(client, customer, technician, admin):
    cid = _post(client, customer).json()["id"]
    url = f"{API}/comments/{cid}"
    assert client.post(f"{url}/reply", headers=customer, json={"reply": "Not mine"}).status_code == 404
    assert client.post(f"{url}/reply", headers=technician, json={"reply": "Thank you!"}).json()["reply"] == "Thank you!"
    assert client.post(f"{url}/flag", headers=customer, json={"reason": "my own"}).status_code == 409
    assert client.post(f"{url}/flag", json={"reason": "no account"}).status_code == 401
    assert client.post(f"{url}/flag", headers=technician, json={"reason": "Never met"}).status_code == 200
    assert _public(client)["total"] == 1  # a report alone doesn't remove it
    item = _queue(client, admin)[0]
    client.post(f"{API}/admin/moderation/{item['id']}", headers=admin, json={"action": "hide"})
    assert _public(client)["total"] == 0
    assert client.post(f"{url}/reply", headers=technician, json={"reply": "Hello"}).status_code == 404
    assert client.get(f"{API}/comments/mine", headers=technician).json() == []

    cid = _post(client, customer, "A second comment").json()["id"]
    assert client.delete(f"{API}/comments/{cid}", headers=technician).status_code == 404
    assert client.delete(f"{API}/comments/{cid}", headers=customer).status_code == 200
    assert _public(client)["total"] == 0


def test_every_review_can_be_read_and_filtered(client):
    detail = client.get(f"{API}/technicians/{SLUG}").json()
    seen, offset = [], 0
    while True:
        page = client.get(REVIEWS, params={"limit": 7, "offset": offset}).json()
        seen += [r["id"] for r in page["items"]]
        offset += 7
        if offset >= page["total"]:
            break
    assert len(seen) == len(set(seen)) == page["total"] == detail["reviewCount"]
    for stars, count in zip((5, 4, 3, 2, 1), detail["ratingBreakdown"], strict=True):
        assert client.get(REVIEWS, params={"rating": stars}).json()["total"] == count
    lowest = [r["rating"] for r in client.get(REVIEWS, params={"sort": "lowest", "limit": 50}).json()["items"]]
    assert lowest == sorted(lowest)
    assert client.get(REVIEWS, params={"withPhotos": True}).json()["total"] == 0
    with SessionLocal() as db:
        db.get(Review, uuid.UUID(seen[0])).photos = ["https://example.com/a.jpg"]
        db.commit()
    assert [r["id"] for r in client.get(REVIEWS, params={"withPhotos": True}).json()["items"]] == [seen[0]]


def test_a_customer_can_change_a_review_and_others_can_report_it(client, customer, technician, admin):
    rid = _finished(client, customer, technician)
    made = client.post(f"{API}/requests/{rid}/review", headers=customer, json={"rating": 2, "comment": "The fault came back"}).json()
    url, new = f"{API}/reviews/{made['id']}", {"rating": 5, "comment": "Repaired again for free, thank you"}
    assert client.patch(url, headers=technician, json=new).status_code == 403
    before = client.get(f"{API}/technicians/{SLUG}").json()["ratingBreakdown"]
    changed = client.patch(url, headers=customer, json=new).json()
    assert changed["rating"] == 5 and changed["editedAt"]
    after = client.get(f"{API}/technicians/{SLUG}").json()["ratingBreakdown"]
    assert (after[0] - before[0], after[3] - before[3]) == (1, -1)

    other = next(e for e in _customers() if e != CUSTOMER)
    assert client.post(f"{url}/flag", headers=customer, json={"reason": "mine"}).status_code == 409
    assert client.post(f"{url}/flag", headers=login(client, other), json={"reason": "Looks fake"}).status_code == 200
    assert client.patch(url, headers=customer, json=new).status_code == 409  # being checked
    assert f"review:{made['id']}" in [i["id"] for i in _queue(client, admin, "review")]


def _customers():
    with SessionLocal() as db:
        return list(db.scalars(select(User.email).where(User.role == "customer", User.status == "active").order_by(User.email)))


def test_deleting_an_account_removes_its_comments(client):
    email = next(e for e in _customers() if e != CUSTOMER)
    assert _post(client, login(client, email)).status_code == 201
    with SessionLocal() as db:
        delete_account(db, db.scalar(select(User).where(User.email == email)))
        db.commit()
    assert _public(client)["total"] == 0
