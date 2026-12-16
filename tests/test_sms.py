import json
from datetime import timedelta

import pytest
from conftest import API, login
from test_notifications import CUSTOMER, TECH, accepted_request

from app.core.config import get_settings
from app.services import notify_email, sms


@pytest.fixture
def texts(monkeypatch):
    """Turn SMS on, deliver synchronously and record messages instead of sending them."""
    sent: list[tuple[str, str]] = []
    monkeypatch.setattr(get_settings(), "sms_provider", "log")
    monkeypatch.setattr(notify_email, "dispatch", lambda job: job())
    monkeypatch.setattr(notify_email, "send_email", lambda **kw: None)
    monkeypatch.setattr(notify_email, "send_sms", lambda phone, message: sent.append((phone, message)))
    return sent


def test_urgent_notifications_are_also_texted(client, texts):
    customer, tech = login(client, CUSTOMER), login(client, TECH)
    client.patch(f"{API}/users/me", headers=tech, json={"phone": "0788 123 456"})

    accepted_request(client, customer, tech, needed_in=timedelta(days=3))
    assert texts == []  # not urgent: in-app only, like email

    accepted_request(client, customer, tech, needed_in=timedelta(hours=6))
    assert len(texts) == 1
    phone, message = texts[0]
    assert phone == "0788 123 456" and message.startswith("Koresha: Urgent request from Maya Lin") and len(message) <= 160

    # Users can turn texts off without turning emails off.
    client.patch(f"{API}/users/me", headers=tech, json={"preferences": {"sms": False}})
    texts.clear()
    accepted_request(client, customer, tech, needed_in=timedelta(hours=6))
    assert texts == []
    client.patch(f"{API}/users/me", headers=tech, json={"preferences": {"sms": True}})


def test_compose_fits_one_sms():
    message = sms.compose("A" * 300, "https://koresha.boitenge.com/technician/dashboard?section=jobs")
    assert len(message) <= 160 and message.endswith("section=jobs") and "…" in message


def test_africastalking_request(monkeypatch):
    monkeypatch.setattr(get_settings(), "sms_provider", "africastalking")
    monkeypatch.setattr(get_settings(), "africastalking_username", "sandbox")
    monkeypatch.setattr(get_settings(), "africastalking_api_key", "at-key")
    monkeypatch.setattr(get_settings(), "africastalking_sender_id", "")
    calls = []

    class Reply:
        def __init__(self, body):
            self.body = body

        def read(self):
            return json.dumps(self.body).encode()

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_urlopen(request, timeout=None):
        calls.append(request)
        status = "Success" if b"250788" in request.data else "InvalidPhoneNumber"
        return Reply({"SMSMessageData": {"Recipients": [{"status": status}]}})

    monkeypatch.setattr(sms.urllib.request, "urlopen", fake_urlopen)
    sms.send_sms("0788 123 456", "Koresha: hello")
    request = calls[0]
    assert request.full_url == "https://api.sandbox.africastalking.com/version1/messaging"
    assert request.get_header("Apikey") == "at-key"
    assert b"to=%2B250788123456" in request.data and b"username=sandbox" in request.data

    sms.send_sms("not a phone", "ignored")  # skipped quietly
    assert len(calls) == 1
