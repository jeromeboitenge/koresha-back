"""Money, bookings and sign-in under real-world conditions: cancellations, late approvals, double taps."""

import asyncio
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import pytest
from conftest import API, CUSTOMER, TECHNICIAN
from sqlalchemy import delete, event, func, select
from sqlalchemy.exc import IntegrityError
from starlette.requests import Request
from test_workflows import _new_request

from app.core.config import get_settings
from app.core.db import SessionLocal, engine
from app.core.enums import AppointmentStatus, NotificationKind
from app.core.middleware import MAX_BODY_BYTES
from app.core.ratelimit import sign_in_guard
from app.core.security import utcnow
from app.main import conflict
from app.models import (
    Appointment,
    Notification,
    Payment,
    RefreshToken,
    RepairRequest,
    ServiceCategory,
    TechnicianService,
    User,
    UserSession,
)
from app.services import jobs, notify_email, payments, push, settlement
from app.services.categories import ensure_categories
from app.services.cleanup import purge_expired
from app.services.reminders import format_when

PHONE = {"phone": "078 123 4567"}
on_postgres = pytest.mark.skipif(engine.dialect.name != "postgresql", reason="SQLite has no row locks")


class Phone:
    """Stands in for the provider: the customer approves whenever a test says so."""

    def __init__(self):
        self.answers = {}
        self.asked = []

    def request_payment(self, *, reference, **_):
        self.asked.append(reference)
        return payments.ChargeResult(reference=reference, status="pending")

    def check_payment(self, reference):
        return payments.ChargeResult(reference=reference, status=self.answers.get(reference, "pending"))


@pytest.fixture
def phone(monkeypatch):
    fake = Phone()
    monkeypatch.setattr(get_settings(), "payments_provider", "mtn_momo")
    monkeypatch.setattr(payments, "request_payment", fake.request_payment)
    monkeypatch.setattr(payments, "check_payment", fake.check_payment)
    return fake


def _accepted(client, customer, technician) -> str:
    rid = _new_request(client, customer).json()["id"]
    assert client.post(f"{API}/requests/{rid}/status", headers=technician, json={"status": "accepted"}).status_code == 200
    return rid


def _pay(client, customer, rid):
    return client.post(f"{API}/requests/{rid}/payments", headers=customer, json=PHONE)


def _statuses(rid) -> list[str]:
    with SessionLocal() as db:
        return list(db.scalars(select(Payment.status).where(Payment.request_id == uuid.UUID(rid)).order_by(Payment.number)))


def _age_payments(rid, **ago):
    with SessionLocal() as db:
        for payment in db.scalars(select(Payment).where(Payment.request_id == uuid.UUID(rid))):
            payment.created_at = utcnow() - timedelta(**ago)
        db.commit()


# ------------------------------------------------------------------ payments


def test_cancelling_a_paid_repair_refunds_it_and_frees_the_time(client, customer, technician, admin, phone):
    rid = _accepted(client, customer, technician)
    starts = (datetime.now(UTC) + timedelta(days=40)).replace(minute=0, second=0, microsecond=0)
    slot = {"title": "Drop-off", "startsAt": starts.isoformat()}
    assert client.post(f"{API}/requests/{rid}/appointments", headers=customer, json=slot).status_code == 201
    payment = _pay(client, customer, rid).json()
    phone.answers[phone.asked[-1]] = "succeeded"
    assert client.get(f"{API}/payments/{payment['id']}", headers=customer).json()["status"] == "succeeded"

    assert client.post(f"{API}/requests/{rid}/status", headers=customer, json={"status": "cancelled"}).status_code == 200
    due = client.get(f"{API}/admin/payments", headers=admin, params={"status": "refund_due"}).json()
    assert payment["id"] in {p["id"] for p in due}
    assert any("will be refunded" in n["title"] for n in client.get(f"{API}/notifications", headers=customer).json())
    with SessionLocal() as db:
        booked = db.scalar(select(Appointment.status).where(Appointment.request_id == uuid.UUID(rid)))
        assert booked == AppointmentStatus.CANCELLED
    # Someone else can now take that time.
    other = _accepted(client, customer, technician)
    assert client.post(f"{API}/requests/{other}/appointments", headers=customer, json=slot).status_code == 201


def test_approval_after_the_page_was_closed_is_noticed(client, customer, technician, phone):
    rid = _accepted(client, customer, technician)
    _pay(client, customer, rid)
    phone.answers[phone.asked[-1]] = "succeeded"
    with SessionLocal() as db:
        settlement.reconcile_payments(db)
    assert _statuses(rid) == ["succeeded"]


def test_two_approved_attempts_keep_one_and_refund_the_other(client, customer, technician, phone):
    rid = _accepted(client, customer, technician)
    assert _pay(client, customer, rid).status_code == 201
    assert _pay(client, customer, rid).status_code == 409  # a double tap doesn't prompt twice
    _age_payments(rid, minutes=2)
    assert _pay(client, customer, rid).status_code == 201
    first, second = phone.asked[-2:]
    phone.answers.update({first: "succeeded", second: "succeeded"})
    with SessionLocal() as db:
        settlement.reconcile_payments(db)
    assert sorted(_statuses(rid)) == ["refund_due", "succeeded"]
    assert client.get(f"{API}/requests/{rid}", headers=customer).json()["payment"]["status"] == "succeeded"


def test_retry_finds_that_the_first_attempt_went_through(client, customer, technician, phone):
    rid = _accepted(client, customer, technician)
    first = _pay(client, customer, rid).json()
    _age_payments(rid, minutes=2)
    phone.answers[phone.asked[-1]] = "succeeded"
    asked = len(phone.asked)
    again = _pay(client, customer, rid).json()
    assert again["id"] == first["id"] and again["status"] == "succeeded" and len(phone.asked) == asked


def test_a_timeout_that_still_charged_the_customer_is_found(client, customer, technician, phone, monkeypatch):
    rid = _accepted(client, customer, technician)
    seen = []

    def times_out(*, reference, **_):
        seen.append(reference)
        raise payments.PaymentError("timeout")

    monkeypatch.setattr(payments, "request_payment", times_out)
    assert _pay(client, customer, rid).status_code == 503
    phone.answers[seen[0]] = "succeeded"
    with SessionLocal() as db:
        settlement.reconcile_payments(db)
    assert _statuses(rid) == ["succeeded"]


def test_price_is_fixed_once_paid(client, customer, technician, phone):
    rid = _accepted(client, customer, technician)
    _pay(client, customer, rid)
    phone.answers[phone.asked[-1]] = "succeeded"
    with SessionLocal() as db:
        settlement.reconcile_payments(db)
    r = client.post(f"{API}/requests/{rid}/quote", headers=technician, json={"amount": 900_000, "note": ""})
    assert r.status_code == 409


def test_only_collected_money_can_be_withdrawn(client, customer, technician, phone):
    def balance():
        return client.get(f"{API}/technician/me/earnings", headers=technician).json()["availableBalance"]

    def finish(rid):
        for step in ("in_progress", "completed"):
            client.post(f"{API}/requests/{rid}/status", headers=technician, json={"status": step})
        client.post(f"{API}/requests/{rid}/confirm", headers=customer)

    before = balance()
    finish(_accepted(client, customer, technician))  # paid in cash
    assert balance() == before
    rid = _accepted(client, customer, technician)
    _pay(client, customer, rid)
    phone.answers[phone.asked[-1]] = "succeeded"
    with SessionLocal() as db:
        settlement.reconcile_payments(db)
    finish(rid)
    assert balance() > before


def test_late_approval_of_an_old_price_is_refunded(client, customer, technician, phone):
    rid = _accepted(client, customer, technician)
    _pay(client, customer, rid)
    with SessionLocal() as db:
        payment = db.scalar(select(Payment).where(Payment.request_id == uuid.UUID(rid)))
        payment.status, payment.failure_reason = "failed", settlement.UNREACHABLE
        db.get(RepairRequest, uuid.UUID(rid)).estimate_cents += 100_000  # a new quote was accepted meanwhile
        db.commit()
        phone.answers[phone.asked[-1]] = "succeeded"
        settlement.reconcile_payments(db)
    assert _statuses(rid) == ["refund_due"]


def test_a_payment_never_answered_does_not_hold_the_price_for_ever(client, customer, technician, phone):
    rid = _accepted(client, customer, technician)
    _pay(client, customer, rid)
    quote = {"amount": 900_000, "note": ""}
    assert client.post(f"{API}/requests/{rid}/quote", headers=technician, json=quote).status_code == 409
    _age_payments(rid, days=3)
    with SessionLocal() as db:
        settlement.reconcile_payments(db)
    assert _statuses(rid) == ["failed"]
    assert client.post(f"{API}/requests/{rid}/quote", headers=technician, json=quote).status_code == 200


# ------------------------------------------------------------------ first start and errors


def test_an_empty_database_gets_the_standard_categories():
    with SessionLocal() as db:
        assert ensure_categories(db) == 0  # never touches existing ones
        before = {c.slug: c.starting_price_cents for c in db.scalars(select(ServiceCategory))}
        db.execute(delete(TechnicianService))
        db.execute(delete(ServiceCategory))
        assert ensure_categories(db) == len(before)
        rows = db.scalars(select(ServiceCategory)).all()
        assert {c.slug: c.starting_price_cents for c in rows} == before
        db.rollback()


def test_only_duplicates_are_reported_as_already_done():
    def answer(message):
        request = Request({"type": "http", "method": "POST", "path": "/x", "headers": []})
        return asyncio.run(conflict(request, IntegrityError("", {}, Exception(message)))).status_code

    assert answer("UNIQUE constraint failed: users.email") == 409
    assert answer("NOT NULL constraint failed: users.email") == 500


# ------------------------------------------------------------------ simultaneous requests


def _together(*calls):
    with ThreadPoolExecutor(len(calls)) as pool:
        return [f.result() for f in [pool.submit(c) for c in calls]]


@on_postgres
def test_two_people_cannot_take_the_same_slot(client, customer, technician):
    rids = [_accepted(client, customer, technician) for _ in range(4)]
    starts = (datetime.now(UTC) + timedelta(days=50)).replace(minute=0, second=0, microsecond=0)
    body = {"title": "Drop-off", "startsAt": starts.isoformat()}
    codes = _together(*(lambda r=r: client.post(f"{API}/requests/{r}/appointments", headers=customer, json=body).status_code for r in rids))
    assert sorted(codes) == [201, 409, 409, 409]


@on_postgres
def test_accept_and_cancel_at_once_do_not_cross(client, customer, technician):
    for _ in range(5):
        rid = _new_request(client, customer).json()["id"]
        url = f"{API}/requests/{rid}/status"
        _together(
            lambda url=url: client.post(url, headers=technician, json={"status": "accepted"}),
            lambda url=url: client.post(url, headers=customer, json={"status": "cancelled"}),
        )
        # Whatever the order, the customer's cancellation holds.
        assert client.get(f"{API}/requests/{rid}", headers=customer).json()["status"] == "cancelled"


@on_postgres
def test_withdrawals_at_once_cannot_exceed_the_balance(client, technician):
    client.put(f"{API}/technician/me/payout-method", headers=technician, json={"label": "MTN MoMo · 0788 123 456"})
    balance = client.get(f"{API}/technician/me/earnings", headers=technician).json()["availableBalance"]
    amount = round(balance * 0.6)
    url = f"{API}/technician/me/payouts"
    codes = _together(*(lambda: client.post(url, headers=technician, json={"amount": amount}).status_code for _ in range(3)))
    assert sorted(codes) == [201, 422, 422]


# ------------------------------------------------------------------ notifications and jobs


def test_nothing_is_sent_for_an_action_that_fails(monkeypatch):
    sent = []
    monkeypatch.setattr(notify_email, "dispatch", sent.append)
    item = push.PendingPush(uuid.uuid4(), NotificationKind.SYSTEM, "title", "body", None)
    with SessionLocal() as db:
        db.scalar(select(func.count(User.id)))
        push.queue_push(db, item)
        with db.begin_nested():
            pass
        assert sent == []
        db.rollback()
        db.commit()
        assert sent == []
        push.queue_push(db, item)
        db.scalar(select(func.count(User.id)))
        with pytest.raises(ValueError), db.begin_nested():
            raise ValueError
        db.commit()
        assert len(sent) == 1  # a retried savepoint doesn't lose the message either


def test_one_failing_job_does_not_stop_the_others(monkeypatch):
    def broken(db, now):
        raise RuntimeError("boom")

    monkeypatch.setattr(jobs, "send_due_reminders", broken)
    with SessionLocal() as db:
        result = jobs.run_scheduled_jobs(db)
    assert result["failed"] == ["sent"] and "reviewRequests" in result


def test_jobs_do_not_run_twice_at_once():
    with SessionLocal() as db, jobs._only_one_run(db) as mine:
        assert mine is True
        with SessionLocal() as other:
            assert jobs.run_scheduled_jobs(other) == {"skipped": "already running"}


def test_cleanup_removes_only_what_is_no_longer_needed(client, customer):
    now = utcnow()
    with SessionLocal() as db:
        user_id = db.scalar(select(User.id).where(User.email == CUSTOMER))
        old = UserSession(user_id=user_id, expires_at=now - timedelta(days=60))
        db.add(old)
        db.flush()
        db.add(RefreshToken(session_id=old.id, token_hash="a" * 64, expires_at=old.expires_at))
        db.commit()
        old_id = old.id
        assert purge_expired(db, now) >= 2
        assert db.scalar(select(UserSession.id).where(UserSession.id == old_id)) is None
    assert client.get(f"{API}/auth/me", headers=customer).status_code == 200


def test_times_are_shown_in_kigali_time():
    assert format_when(datetime(2027, 1, 4, 12, 0, tzinfo=UTC)) == "Mon, Jan 04 at 14:00 (Kigali time)"


# ------------------------------------------------------------------ accounts and requests


def test_changing_email_needs_the_password(client, customer):
    for extra in ({}, {"currentPassword": "wrong-password"}):
        r = client.patch(f"{API}/users/me", headers=customer, json={"email": "stolen@example.com", **extra})
        assert r.status_code == 400
    # Saving the profile with the same email needs no password.
    assert client.patch(f"{API}/users/me", headers=customer, json={"email": CUSTOMER, "city": "Kigali"}).status_code == 200


def test_password_guessing_from_many_addresses_is_stopped(client, monkeypatch):
    monkeypatch.setattr(get_settings(), "rate_limit_enabled", True)
    email = "guessed@example.com"
    try:
        for _ in range(sign_in_guard.MAX_FAILURES):
            assert client.post(f"{API}/auth/login", json={"email": email, "password": "nope"}).status_code == 401
        assert client.post(f"{API}/auth/login", json={"email": email, "password": "nope"}).status_code == 429
        assert not sign_in_guard.blocked(TECHNICIAN)
    finally:
        sign_in_guard.clear(email)


def test_technicians_sign_up_with_real_categories(client):
    body = {
        "fullName": "Made Up",
        "email": "made.up@example.com",
        "password": "Strong#Pass2026",
        "role": "technician",
        "phone": "+250788000111",
        "city": "Kigali",
        "specialties": ["not-a-category"],
        "experienceYears": 2,
    }
    assert client.post(f"{API}/auth/register", json=body).status_code == 422


def test_oversized_bodies_are_refused(client):
    headers = {"Content-Type": "application/json"}
    big = b"x" * (MAX_BODY_BYTES + 1)
    assert client.post(f"{API}/auth/login", content=big, headers=headers).status_code == 413
    chunks = (b"x" * 500_000 for _ in range(10))  # no announced size
    assert client.post(f"{API}/auth/login", content=chunks, headers=headers).status_code in (400, 413)


def test_public_pages_are_cacheable_and_private_ones_are_not(client, customer):
    for path in ("/categories", "/technicians", "/stats", "/technicians/marcus-vance"):
        assert "public" in client.get(f"{API}{path}").headers["cache-control"]
    for path in ("/requests", "/auth/me", "/notifications"):
        assert client.get(f"{API}{path}", headers=customer).headers["cache-control"] == "no-store"
    assert client.get("/health", headers={"X-Request-ID": "bad id\twith spaces"}).headers["x-request-id"] != "bad id\twith spaces"


def test_lists_do_not_query_once_per_row(client, customer, admin):
    def queries(path, headers=None):
        count = 0

        def counter(*_):
            nonlocal count
            count += 1

        event.listen(engine, "before_cursor_execute", counter)
        try:
            assert client.get(f"{API}{path}", headers=headers or {}).status_code == 200
        finally:
            event.remove(engine, "before_cursor_execute", counter)
        return count

    for _ in range(5):
        _new_request(client, customer)
    with SessionLocal() as db:
        assert (db.scalar(select(func.count(RepairRequest.id))) or 0) > 15
        assert (db.scalar(select(func.count(Notification.id))) or 0) > 5
    assert queries("/requests", customer) <= 15
    assert queries("/admin/users?limit=200", admin) <= 10
    assert queries("/technicians?limit=100") <= 4
