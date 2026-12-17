from conftest import API, login


def test_typing_and_seen(client, customer, technician):
    conv = next(c for c in client.get(f"{API}/conversations", headers=customer).json() if c["requestCode"] == "REQ-2048")
    cid = conv["id"]
    presence = f"{API}/conversations/{cid}/presence"

    assert client.get(presence, headers=technician).json() == {"otherTyping": False}
    assert client.post(f"{API}/conversations/{cid}/typing", headers=customer).status_code == 200
    assert client.get(presence, headers=technician).json() == {"otherTyping": True}
    assert client.get(presence, headers=customer).json() == {"otherTyping": False}  # not your own

    # Sending the message ends "typing…"; the message shows as seen once the other side opens the chat.
    sent = client.post(f"{API}/conversations/{cid}/messages", headers=customer, json={"body": "On my way."}).json()
    assert client.get(presence, headers=technician).json() == {"otherTyping": False}
    mine = next(m for m in client.get(f"{API}/conversations/{cid}/messages", headers=customer).json() if m["id"] == sent["id"])
    assert mine["readAt"] is None
    client.get(f"{API}/conversations/{cid}/messages", headers=technician)
    mine = next(m for m in client.get(f"{API}/conversations/{cid}/messages", headers=customer).json() if m["id"] == sent["id"])
    assert mine["readAt"] is not None

    outsider = login(client, "maya.lin@demo.koresha")
    assert client.get(presence, headers=outsider).status_code == 404
    assert client.post(f"{API}/conversations/{cid}/typing", headers=outsider).status_code == 404
