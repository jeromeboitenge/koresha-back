from datetime import datetime, timedelta

from conftest import API
from test_workflows import _new_request

from app.services.availability import RWANDA, validate_hours

AVAILABILITY = f"{API}/technicians/marcus-vance/availability"


def test_default_hours_and_slots(client):
    days = client.get(AVAILABILITY, params={"days": 7}).json()
    assert len(days) == 7
    sunday = next(d for d in days if datetime.fromisoformat(d["date"]).weekday() == 6)
    assert sunday["open"] is False and sunday["slots"] == []
    monday = next(d for d in days if datetime.fromisoformat(d["date"]).weekday() == 0)
    assert [s["time"] for s in monday["slots"]][:2] == ["08:00", "09:00"] and monday["slots"][-1]["time"] == "17:00"
    # Slots are in Rwanda time (UTC+2) and nothing in the past is bookable.
    now = datetime.now(RWANDA)
    for day in days:
        for slot in day["slots"]:
            starts = datetime.fromisoformat(slot["startsAt"])
            assert starts.utcoffset() is not None
            if starts <= now:
                assert slot["available"] is False


def test_requested_times_are_taken(client, customer):
    days = client.get(AVAILABILITY, params={"days": 14}).json()
    free = next(s for d in days[2:] for s in d["slots"] if s["available"])
    _new_request(client, customer, preferredAt=free["startsAt"])
    days = client.get(AVAILABILITY, params={"days": 14}).json()
    slot = next(s for d in days for s in d["slots"] if s["startsAt"] == free["startsAt"])
    assert slot["available"] is False


def test_technician_sets_hours(client, technician):
    hours = {"mon": ["10:00", "12:00"], "tue": None, "wed": None, "thu": None, "fri": None, "sat": None, "sun": None}
    r = client.put(f"{API}/technician/me/hours", headers=technician, json={"hours": hours})
    assert r.status_code == 200, r.text
    assert r.json()["workingHours"]["mon"] == ["10:00", "12:00"]
    assert client.get(f"{API}/technicians/marcus-vance").json()["workingHours"]["tue"] is None

    days = client.get(AVAILABILITY, params={"days": 7}).json()
    for day in days:
        weekday = datetime.fromisoformat(day["date"]).weekday()
        assert day["open"] is (weekday == 0)
        if weekday == 0:
            assert [s["time"] for s in day["slots"]] == ["10:00", "11:00"]

    bad = {**hours, "mon": ["12:00", "10:00"]}
    assert client.put(f"{API}/technician/me/hours", headers=technician, json={"hours": bad}).status_code == 422
    closed = dict.fromkeys(hours)
    assert client.put(f"{API}/technician/me/hours", headers=technician, json={"hours": closed}).status_code == 422
    # Back to the defaults for the other tests in this module.
    client.put(
        f"{API}/technician/me/hours",
        headers=technician,
        json={"hours": {d: ["08:00", "18:00"] for d in ("mon", "tue", "wed", "thu", "fri")} | {"sat": ["09:00", "16:00"], "sun": None}},
    )


def test_validate_hours_messages():
    assert validate_hours({"mon": ["08:00", "09:30"]})["tue"] is None
    for bad in ({"mon": ["8am", "9pm"]}, {"mon": ["25:00", "26:00"]}, {}):
        try:
            validate_hours(bad)
        except ValueError:
            continue
        raise AssertionError(f"{bad} should be rejected")
    assert timedelta(hours=2) == RWANDA.utcoffset(None)
