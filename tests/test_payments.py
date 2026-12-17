import json

import pytest
from conftest import API
from test_disputes import PROBLEM, _completed
from test_workflows import _new_request

from app.core.config import get_settings
from app.services import payments

PHONE = {"phone": "078 123 4567"}


@pytest.fixture
def provider(monkeypatch):
    def use(name: str, **extra):
        monkeypatch.setattr(get_settings(), "payments_provider", name)
        for key, value in extra.items():
            monkeypatch.setattr(get_settings(), key, value)

    return use


def test_payments_are_off_by_default(client, customer, technician):
    assert client.get(f"{API}/payments/config").json() == {"enabled": False, "provider": "", "label": ""}
    rid = _new_request(client, customer).json()["id"]
    client.post(f"{API}/requests/{rid}/status", headers=technician, json={"status": "accepted"})
    assert client.post(f"{API}/requests/{rid}/payments", headers=customer, json=PHONE).status_code == 409


def test_test_payment_flow_and_refund(client, customer, technician, admin, provider):
    provider("test")
    assert client.get(f"{API}/payments/config").json()["enabled"] is True
    rid = _new_request(client, customer).json()["id"]
    # Not before the technician accepts.
    assert client.post(f"{API}/requests/{rid}/payments", headers=customer, json=PHONE).status_code == 409
    client.post(f"{API}/requests/{rid}/status", headers=technician, json={"status": "accepted"})
    assert client.post(f"{API}/requests/{rid}/payments", headers=technician, json=PHONE).status_code == 403
    assert client.post(f"{API}/requests/{rid}/payments", headers=customer, json={"phone": "12345"}).status_code == 422

    r = client.post(f"{API}/requests/{rid}/payments", headers=customer, json=PHONE)
    assert r.status_code == 201, r.text
    payment = r.json()
    assert payment["status"] == "succeeded" and payment["code"].startswith("PAY-") and payment["provider"] == "test"
    assert payment["phone"] == "2507•••••567"
    assert client.get(f"{API}/requests/{rid}", headers=customer).json()["payment"]["id"] == payment["id"]
    assert client.post(f"{API}/requests/{rid}/payments", headers=customer, json=PHONE).status_code == 409  # paid once
    assert any("paid for" in n["title"] for n in client.get(f"{API}/notifications", headers=technician).json())

    # A dispute that ends in a refund flags the payment; the administrator records the transfer.
    for step in ("in_progress", "completed"):
        client.post(f"{API}/requests/{rid}/status", headers=technician, json={"status": step})
    dispute = client.post(f"{API}/requests/{rid}/dispute", headers=customer, json=PROBLEM).json()
    client.post(f"{API}/admin/disputes/{dispute['id']}/resolve", headers=admin, json={"outcome": "refund", "note": "Refund it."})
    due = client.get(f"{API}/admin/payments", headers=admin, params={"status": "refund_due"}).json()
    assert [p["id"] for p in due] == [payment["id"]]
    r = client.post(f"{API}/admin/payments/{payment['id']}/refunded", headers=admin, json={"reference": "MTN-REF-123"})
    assert r.json()["status"] == "refunded" and r.json()["refundReference"] == "MTN-REF-123"
    assert client.post(f"{API}/admin/payments/{payment['id']}/refunded", headers=admin, json={"reference": "again"}).status_code == 409


def test_normalize_phone():
    assert payments.normalize_phone("0781234567") == "250781234567"
    assert payments.normalize_phone("+250 72 123 4567") == "250721234567"
    for bad in ("0612345678", "07812345", "hello"):
        with pytest.raises(ValueError):
            payments.normalize_phone(bad)


class FakeMtn:
    """Stands in for MTN's API: records each call and answers like MTN does."""

    def __init__(self, final_status="SUCCESSFUL"):
        self.calls = []
        self.final_status = final_status

    def __call__(self, request, timeout=None):
        self.calls.append(request)
        url = request.full_url
        if url.endswith("/collection/token/"):
            return self._reply(200, {"access_token": "tok", "token_type": "access_token", "expires_in": 3600})
        if url.endswith("/collection/v1_0/requesttopay"):
            return self._reply(202, None)
        return self._reply(200, {"status": self.final_status, "reason": "APPROVAL_REJECTED" if self.final_status == "FAILED" else None})

    @staticmethod
    def _reply(code, body):
        return _Response(json.dumps(body).encode() if body is not None else b"", code)


class _Response:
    def __init__(self, raw: bytes, status: int):
        self.raw, self.status = raw, status

    def read(self):
        return self.raw

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


@pytest.mark.parametrize("final,expected", [("SUCCESSFUL", "succeeded"), ("FAILED", "failed")])
def test_mtn_momo_request_to_pay(client, customer, technician, provider, monkeypatch, final, expected):
    provider(
        "mtn_momo",
        mtn_momo_subscription_key="sub-key",
        mtn_momo_api_user="api-user",
        mtn_momo_api_key="api-key",
        mtn_momo_environment="sandbox",
        mtn_momo_currency="EUR",
    )
    fake = FakeMtn(final)
    monkeypatch.setattr(payments.urllib.request, "urlopen", fake)
    monkeypatch.setattr(payments, "_token", None)

    rid = _new_request(client, customer).json()["id"]
    client.post(f"{API}/requests/{rid}/status", headers=technician, json={"status": "accepted"})
    r = client.post(f"{API}/requests/{rid}/payments", headers=customer, json=PHONE)
    assert r.status_code == 201, r.text
    assert r.json()["status"] == "pending"  # waiting for approval on the phone

    token_call, pay_call = fake.calls[0], fake.calls[1]
    assert token_call.get_header("Authorization").startswith("Basic ")
    assert pay_call.get_header("Ocp-apim-subscription-key") == "sub-key"
    assert pay_call.get_header("X-target-environment") == "sandbox"
    assert pay_call.get_header("X-reference-id")
    body = json.loads(pay_call.data)
    assert body["payer"] == {"partyIdType": "MSISDN", "partyId": "250781234567"} and body["currency"] == "EUR"

    r = client.get(f"{API}/payments/{r.json()['id']}", headers=customer)
    assert r.json()["status"] == expected
    if expected == "failed":
        assert r.json()["failureReason"] == "approval rejected"
        # The customer can try again.
        assert client.post(f"{API}/requests/{rid}/payments", headers=customer, json=PHONE).status_code == 201


def test_completed_job_with_refund_is_not_disputable_twice(client, customer, technician, admin):
    job = _completed(client, customer, technician)
    d = client.post(f"{API}/requests/{job['id']}/dispute", headers=customer, json=PROBLEM).json()
    client.post(f"{API}/admin/disputes/{d['id']}/resolve", headers=admin, json={"outcome": "refund", "note": "Refund it."})
    assert client.post(f"{API}/requests/{job['id']}/dispute", headers=customer, json=PROBLEM).status_code == 409
