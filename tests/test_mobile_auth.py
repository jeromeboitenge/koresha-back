"""The phone app gets its refresh token in the body (no cookies) and sends it back in a header."""

from conftest import API

MOBILE = {"X-Koresha-Client": "mobile"}
LOGIN = {"email": "marcus.vance@demo.koresha", "password": "Koresha#2026"}


def test_mobile_sign_in_refresh_and_sign_out(client):
    client.cookies.clear()
    r = client.post(f"{API}/auth/login", headers=MOBILE, json=LOGIN)
    assert r.status_code == 200, r.text
    first = r.json()["refreshToken"]
    assert first and "koresha_refresh" not in r.cookies

    r = client.post(f"{API}/auth/refresh", headers=MOBILE | {"X-Refresh-Token": first})
    assert r.status_code == 200, r.text
    second = r.json()["refreshToken"]
    assert second and second != first
    assert client.get(f"{API}/auth/me", headers={"Authorization": f"Bearer {r.json()['accessToken']}"}).status_code == 200

    assert client.post(f"{API}/auth/logout", headers=MOBILE | {"X-Refresh-Token": second}).status_code == 200
    r = client.post(f"{API}/auth/refresh", headers=MOBILE | {"X-Refresh-Token": second})
    assert r.status_code == 401


def test_mobile_refresh_needs_the_token(client):
    assert client.post(f"{API}/auth/refresh", headers=MOBILE).status_code == 401


def test_browser_sign_in_still_uses_the_cookie(client):
    r = client.post(f"{API}/auth/login", headers={"X-Koresha-Client": "web"}, json=LOGIN)
    assert r.status_code == 200
    assert r.json()["refreshToken"] is None and "koresha_refresh" in r.cookies
