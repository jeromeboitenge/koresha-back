import os

# In-memory SQLite by default; set TEST_DATABASE_URL to an empty PostgreSQL database to test on that
# (CI does both). Its tables are dropped and recreated.
os.environ["DATABASE_URL"] = os.environ.get("TEST_DATABASE_URL") or "sqlite://"
os.environ["RATE_LIMIT_ENABLED"] = "false"
os.environ["ALLOW_DEV_TOKENS"] = "true"
# The seeded jobs were paid in cash; most tests need a balance to withdraw (see test_trust.py for the default).
os.environ["CASH_JOBS_WITHDRAWABLE"] = "true"
os.environ["PAYOUT_CHANGE_HOLD_HOURS"] = "0"

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.core.db import Base, SessionLocal, engine  # noqa: E402
from app.main import app  # noqa: E402
from app.seed import DEMO_PASSWORD, Seeder  # noqa: E402

API = "/api/v1"
CUSTOMER = "jordan.ellis@demo.koresha"
TECHNICIAN = "marcus.vance@demo.koresha"
ADMIN = "claire.sutton@demo.koresha"


@pytest.fixture(scope="module", autouse=True)
def seeded_db():
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    with SessionLocal() as db:
        seeder = Seeder(db)
        for step in (
            seeder.categories,
            seeder.people,
            seeder.technicians,
            seeder.history,
            seeder.featured_reviews,
            seeder.showcase,
            seeder.finalize,
        ):
            step()
        db.commit()
    yield


@pytest.fixture(autouse=True)
def no_background_emails(monkeypatch):
    """Tests don't send notification emails unless they opt in (see test_notifications.py)."""
    from app.services import notify_email

    monkeypatch.setattr(notify_email, "dispatch", lambda job: None)


@pytest.fixture
def client():
    return TestClient(app, headers={"X-Koresha-Client": "web"})


def login(client: TestClient, email: str, password: str = DEMO_PASSWORD) -> dict:
    response = client.post(f"{API}/auth/login", json={"email": email, "password": password})
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['accessToken']}"}


@pytest.fixture
def customer(client):
    return login(client, CUSTOMER)


@pytest.fixture
def technician(client):
    return login(client, TECHNICIAN)


@pytest.fixture
def admin(client):
    return login(client, ADMIN)
