"""Rwandan francs, Rwandan places and distance search."""

import sqlite3

import pytest
from conftest import API

from app.services.currency import money_label, usd_text_to_rwf
from app.services.geo import distance_km

KIGALI = (-1.9441, 30.0619)  # city centre


def test_money_is_shown_in_rwandan_francs():
    assert money_label(6_300_000) == "RWF 63,000"
    assert money_label(15_000_000, "+") == "RWF 150,000+"


def test_usd_amounts_convert_to_the_nearest_100_francs():
    # Same SQL as migration 0005: $45.00 → RWF 63,000; $12.34 → 17,276 → RWF 17,300.
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE t (price_cents INTEGER)")
    db.executemany("INSERT INTO t VALUES (?)", [(4500,), (1234,)])
    db.execute("UPDATE t SET price_cents = ROUND(price_cents * 14.0 / 100.0) * 10000")
    assert [row[0] for row in db.execute("SELECT price_cents FROM t")] == [6_300_000, 1_730_000]


def test_demo_marketplace_is_in_rwanda(client):
    marcus = client.get(f"{API}/technicians/marcus-vance").json()
    assert marcus["location"] == "Gasabo, Kigali"
    assert marcus["services"][0]["priceLabel"].startswith("RWF ")
    assert -3 < marcus["latitude"] < -1 and 28 < marcus["longitude"] < 31  # inside Rwanda


def test_distance_km():
    assert distance_km(*KIGALI, *KIGALI) == 0
    assert distance_km(*KIGALI, -2.5967, 29.7394) == pytest.approx(80.9, abs=0.5)  # Huye


def test_nearest_sort_and_distances(client):
    items = client.get(f"{API}/technicians", params={"sort": "nearest", "lat": KIGALI[0], "lng": KIGALI[1]}).json()["items"]
    distances = [t["distanceKm"] for t in items if t["distanceKm"] is not None]
    assert distances == sorted(distances) and distances[0] < 10  # a Kigali workshop comes first
    # Without a location there are no distances.
    plain = client.get(f"{API}/technicians").json()["items"]
    assert all(t["distanceKm"] is None for t in plain)
    # Coordinates are validated.
    assert client.get(f"{API}/technicians", params={"lat": 200, "lng": 30}).status_code == 422


def test_price_range_text_is_converted():
    assert usd_text_to_rwf("$95 – $260") == "RWF 133,000 – 364,000"
    assert usd_text_to_rwf("$150+") == "RWF 210,000+"
    assert usd_text_to_rwf("Same day") == "Same day"


def test_demo_category_price_ranges_are_in_francs(client):
    categories = client.get(f"{API}/categories").json()
    prices = [r["price"] for c in categories for r in c["repairs"]]
    assert prices and all("$" not in p and p.startswith("RWF") for p in prices)
