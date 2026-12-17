import base64

from conftest import API, login
from test_workflows import _new_request

# A 1×1 PNG.
PNG = (
    "data:image/png;base64,"
    + base64.b64encode(
        bytes.fromhex(
            "89504e470d0a1a0a0000000d4948445200000001000000010806000000"
            "1f15c4890000000d49444154789c6360000002000154a24f5d0000000049454e44ae426082"
        )
    ).decode()
)


def test_customer_and_technician_add_photos(client, customer, technician):
    rid = _new_request(client, customer).json()["id"]

    r = client.post(f"{API}/requests/{rid}/photos", headers=customer, json={"image": PNG})
    assert r.status_code == 201, r.text
    photos = r.json()["photos"]
    assert len(photos) == 1 and photos[0]["byTechnician"] is False and photos[0]["url"].startswith("data:image/png")

    r = client.post(f"{API}/requests/{rid}/photos", headers=technician, json={"image": PNG})
    assert [p["byTechnician"] for p in r.json()["photos"]] == [False, True]
    notes = client.get(f"{API}/notifications", headers=customer).json()
    assert any("added a photo" in n["title"] for n in notes)

    # Only the two people on the repair can add photos, and only valid images.
    outsider = login(client, "maya.lin@demo.koresha")
    assert client.post(f"{API}/requests/{rid}/photos", headers=outsider, json={"image": PNG}).status_code == 404
    fake = "data:image/png;base64," + base64.b64encode(b"not really an image at all, sorry").decode()
    assert client.post(f"{API}/requests/{rid}/photos", headers=customer, json={"image": fake}).status_code == 422

    # Each person removes only their own photos.
    tech_photo = r.json()["photos"][1]["id"]
    assert client.delete(f"{API}/requests/{rid}/photos/{tech_photo}", headers=customer).status_code == 403
    r = client.delete(f"{API}/requests/{rid}/photos/{tech_photo}", headers=technician)
    assert r.status_code == 200 and len(r.json()["photos"]) == 1


def test_photo_limit_and_closed_requests(client, customer):
    rid = _new_request(client, customer).json()["id"]
    for _ in range(8):
        assert client.post(f"{API}/requests/{rid}/photos", headers=customer, json={"image": PNG}).status_code == 201
    assert client.post(f"{API}/requests/{rid}/photos", headers=customer, json={"image": PNG}).status_code == 409

    other = _new_request(client, customer).json()["id"]
    client.post(f"{API}/requests/{other}/status", headers=customer, json={"status": "cancelled"})
    assert client.post(f"{API}/requests/{other}/photos", headers=customer, json={"image": PNG}).status_code == 409
