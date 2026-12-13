import base64
import hashlib
import json
import urllib.parse

import pytest
from conftest import ADMIN, API, login

from app.core.config import Settings
from app.services import email as email_service
from app.services import media as media_service

JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 64
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


def data_url(mime: str, raw: bytes) -> str:
    return f"data:{mime};base64,{base64.b64encode(raw).decode()}"


def register_technician(client, email: str) -> tuple[dict, dict]:
    r = client.post(
        f"{API}/auth/register",
        json={
            "fullName": "Aline Uwase",
            "email": email,
            "password": "Strong#Pass2026",
            "role": "technician",
            "phone": "+250782000000",
            "city": "Kigali",
            "specialties": ["smartphone-tablet"],
            "experienceYears": 4,
        },
    )
    assert r.status_code == 201, r.text
    body = r.json()
    return body, {"Authorization": f"Bearer {body['accessToken']}"}


def test_technician_onboarding_flow(client):
    body, headers = register_technician(client, "aline.onboarding@example.com")
    assert body["user"]["emailVerified"] is False
    code = body["devCode"]
    assert code and len(code) == 6

    me = client.get(f"{API}/technician/me", headers=headers).json()
    assert (me["emailVerified"], me["hasPhoto"], me["hasLocation"], me["onboardingComplete"]) == (False, False, False, False)

    # A resend straight after registering hits the cooldown.
    assert client.post(f"{API}/auth/email/send", headers=headers).status_code == 429

    wrong = "000000" if code != "000000" else "111111"
    r = client.post(f"{API}/auth/email/verify", headers=headers, json={"code": wrong})
    assert r.status_code == 400 and "attempts left" in r.json()["error"]["message"]
    r = client.post(f"{API}/auth/email/verify", headers=headers, json={"code": code})
    assert r.status_code == 200 and r.json()["emailVerified"] is True

    # Admin cannot approve before the photo and location are in.
    admin = login(client, ADMIN)
    profile_id = me["profileId"]
    r = client.post(f"{API}/admin/verifications/{profile_id}", headers=admin, json={"status": "verified"})
    assert r.status_code == 409

    r = client.put(f"{API}/technician/me/photo", headers=headers, json={"image": data_url("image/jpeg", JPEG)})
    assert r.status_code == 200 and r.json()["hasPhoto"] is True

    r = client.put(f"{API}/technician/me/location", headers=headers, json={"latitude": -1.9441, "longitude": 30.0619, "accuracy": 12.4})
    assert r.status_code == 200
    me = r.json()
    assert me["hasLocation"] and me["onboardingComplete"] and me["latitude"] == pytest.approx(-1.9441)

    queue = client.get(f"{API}/admin/verifications", headers=admin).json()
    entry = next(v for v in queue if v["id"] == profile_id)
    assert entry["onboardingComplete"] and entry["emailVerified"] and entry["hasPhoto"]
    assert entry["latitude"] == pytest.approx(-1.9441)

    r = client.post(f"{API}/admin/verifications/{profile_id}", headers=admin, json={"status": "verified"})
    assert r.status_code == 200 and r.json()["status"] == "verified"


def test_code_locks_after_too_many_attempts(client):
    body, headers = register_technician(client, "aline.attempts@example.com")
    code = body["devCode"]
    wrong = "000000" if code != "000000" else "111111"
    statuses = [client.post(f"{API}/auth/email/verify", headers=headers, json={"code": wrong}).status_code for _ in range(5)]
    assert statuses[:4] == [400] * 4 and statuses[4] == 429
    # Even the right code is refused once the code is locked; a new one must be requested.
    assert client.post(f"{API}/auth/email/verify", headers=headers, json={"code": code}).status_code == 429


@pytest.mark.parametrize(
    ("image", "expected"),
    [
        ("data:text/plain;base64,aGVsbG8gd29ybGQgaGVsbG8gd29ybGQ=", 422),  # not an image type
        (data_url("image/png", JPEG), 422),  # declared PNG, actually JPEG bytes
        (data_url("image/jpeg", b"\xff\xd8\xff" + b"\x00" * 2_000_001), 413),  # too large
    ],
    # Short ids: pytest puts the test id in an environment variable, which Windows caps at 32,767 characters.
    ids=["not-an-image", "wrong-type", "too-large"],
)
def test_photo_validation(client, image, expected):
    _, headers = register_technician(client, f"aline.photo{expected}{len(image) % 997}@example.com")
    r = client.put(f"{API}/technician/me/photo", headers=headers, json={"image": image})
    assert r.status_code == expected, r.text


def test_location_validation(client):
    _, headers = register_technician(client, "aline.location@example.com")
    assert client.put(f"{API}/technician/me/location", headers=headers, json={"latitude": 120, "longitude": 30}).status_code == 422
    assert client.put(f"{API}/technician/me/location", headers=headers, json={"latitude": 0, "longitude": 0}).status_code == 422


def test_public_profile_includes_workshop_location(client):
    tech = client.get(f"{API}/technicians/marcus-vance").json()
    assert tech["latitude"] == pytest.approx(-1.9536) and tech["longitude"] == pytest.approx(30.0925)  # Kimihurura, Kigali


class FakeResponse:
    def __init__(self, payload: dict, status: int = 200):
        self.status = status
        self._payload = payload

    def read(self) -> bytes:
        return json.dumps(self._payload).encode()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_brevo_request(monkeypatch):
    settings = Settings(brevo_api_key="xkeysib-test", email_from_address="hello@example.com")
    monkeypatch.setattr(email_service, "get_settings", lambda: settings)
    sent = {}

    def fake_urlopen(request, timeout):
        sent["url"], sent["headers"], sent["body"] = request.full_url, dict(request.headers), json.loads(request.data)
        return FakeResponse({"messageId": "1"}, status=201)

    monkeypatch.setattr(email_service.urllib.request, "urlopen", fake_urlopen)
    email_service.send_email("aline@example.com", "Aline", "Code", "text 123456", "<p>123456</p>")
    assert sent["url"] == email_service.BREVO_ENDPOINT
    assert sent["headers"]["Api-key"] == "xkeysib-test"
    assert sent["body"]["sender"]["email"] == "hello@example.com"
    assert sent["body"]["to"] == [{"email": "aline@example.com", "name": "Aline"}]


def test_email_refused_in_production_without_config(monkeypatch):
    settings = Settings(app_env="production", secret_key="x" * 40, cookie_secure=True, allow_dev_tokens=False)
    monkeypatch.setattr(email_service, "get_settings", lambda: settings)
    with pytest.raises(email_service.EmailDeliveryError):
        email_service.send_email("a@example.com", "A", "s", "t", "h")


def test_cloudinary_signed_upload(monkeypatch):
    settings = Settings(cloudinary_url="cloudinary://123456:s3cret@demo-cloud")
    monkeypatch.setattr(media_service, "get_settings", lambda: settings)
    sent = {}

    def fake_urlopen(request, timeout):
        sent["url"] = request.full_url
        sent["form"] = dict(urllib.parse.parse_qsl(request.data.decode()))
        return FakeResponse({"secure_url": "https://res.cloudinary.com/demo-cloud/image/upload/v1/koresha/profiles/u1.jpg"})

    monkeypatch.setattr(media_service.urllib.request, "urlopen", fake_urlopen)
    url = media_service.store_profile_photo("u1", media_service.parse_photo(data_url("image/png", PNG)))

    form = sent["form"]
    assert sent["url"] == "https://api.cloudinary.com/v1_1/demo-cloud/image/upload"
    assert form["api_key"] == "123456" and form["public_id"] == "u1" and form["folder"] == "koresha/profiles"
    signed = {k: form[k] for k in ("folder", "invalidate", "overwrite", "public_id", "timestamp")}
    expected = hashlib.sha1(("&".join(f"{k}={signed[k]}" for k in sorted(signed)) + "s3cret").encode()).hexdigest()
    assert form["signature"] == expected
    assert url == "https://res.cloudinary.com/demo-cloud/image/upload/c_fill,g_face,w_400,h_400,q_auto,f_auto/v1/koresha/profiles/u1.jpg"


def test_password_reset_unavailable_in_production_without_email(client, monkeypatch):
    from app.api import auth as auth_api

    settings = Settings(app_env="production", secret_key="x" * 40, cookie_secure=True, allow_dev_tokens=False)
    monkeypatch.setattr(auth_api, "get_settings", lambda: settings)
    r = client.post(f"{API}/auth/password/forgot", json={"email": "someone@example.com"})
    assert r.status_code == 503
