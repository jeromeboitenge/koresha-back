"""New customers confirm their email with a code before they can request repairs or message."""

from datetime import UTC, datetime, timedelta

from conftest import API, CUSTOMER, login


def new_customer(client, email: str) -> tuple[dict, dict]:
    r = client.post(f"{API}/auth/register", json={"fullName": "Claudine Umutoni", "email": email, "password": "Strong#Pass2026"})
    assert r.status_code == 201, r.text
    body = r.json()
    return body, {"Authorization": f"Bearer {body['accessToken']}"}


def repair(headers: dict) -> dict:
    return {
        "technicianId": "marcus-vance",
        "serviceName": "Full Laptop Diagnostic",
        "device": "Dell Latitude",
        "issue": "Won't power on after a storm.",
        "serviceMode": "In-shop",
        "contactName": "Claudine Umutoni",
        "contact": "+250788111222",
        "preferredAt": (datetime.now(UTC) + timedelta(days=3)).isoformat(),
    }


def test_new_customer_must_verify_before_acting(client):
    body, headers = new_customer(client, "claudine.new@example.com")
    assert body["user"]["emailVerified"] is False
    assert body["devCode"] and len(body["devCode"]) == 6  # the sign-up code was emailed

    # Browsing works; taking actions doesn't until the email is confirmed.
    assert client.get(f"{API}/auth/me", headers=headers).status_code == 200
    r = client.post(f"{API}/requests", headers=headers, json=repair(headers))
    assert r.status_code == 403 and "Confirm your email" in r.json()["error"]["message"]
    assert client.post(f"{API}/conversations", headers=headers, json={"technicianId": "marcus-vance"}).status_code == 403

    r = client.post(f"{API}/auth/email/verify", headers=headers, json={"code": body["devCode"]})
    assert r.status_code == 200 and r.json()["emailVerified"] is True and r.json()["role"] == "customer"
    assert client.post(f"{API}/requests", headers=headers, json=repair(headers)).status_code == 201
    assert client.post(f"{API}/conversations", headers=headers, json={"technicianId": "marcus-vance"}).status_code == 200


def test_existing_customers_are_already_verified(client):
    headers = login(client, CUSTOMER)
    assert client.get(f"{API}/auth/me", headers=headers).json()["emailVerified"] is True
