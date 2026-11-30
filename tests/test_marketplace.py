from conftest import API


def test_categories_include_live_counts(client):
    cats = client.get(f"{API}/categories").json()
    assert len(cats) == 9
    laptops = next(c for c in cats if c["id"] == "computer-laptop")
    assert laptops["technicianCount"] >= 2 and laptops["repairs"]
    assert client.get(f"{API}/categories/nope").status_code == 404


def test_technician_search_filters_and_sorts(client):
    page = client.get(f"{API}/technicians").json()
    ids = [t["id"] for t in page["items"]]
    assert "marcus-vance" in ids and "noah-alvarez" not in ids  # applicants without services are hidden
    assert page["items"][0]["verified"]

    verified = client.get(f"{API}/technicians", params={"verifiedOnly": "true"}).json()["items"]
    assert all(t["verified"] for t in verified) and "sofia-morales" not in [t["id"] for t in verified]

    tv = client.get(f"{API}/technicians", params={"category": "television"}).json()["items"]
    assert [t["id"] for t in tv] == ["david-okafor"]

    by_price = client.get(f"{API}/technicians", params={"sort": "price-low"}).json()["items"]
    prices = [t["startingPrice"] for t in by_price]
    assert prices == sorted(prices)

    q = client.get(f"{API}/technicians", params={"q": "micro-soldering", "location": "Austin"}).json()["items"]
    assert [t["id"] for t in q] == ["marcus-vance"]


def test_technician_profile(client):
    t = client.get(f"{API}/technicians/marcus-vance").json()
    assert sum(t["ratingBreakdown"]) == t["reviewCount"] and t["reviews"] and t["services"]
    assert client.get(f"{API}/technicians/unknown").status_code == 404


def test_platform_stats(client):
    stats = client.get(f"{API}/stats").json()
    assert stats["verifiedTechnicians"] == 5 and stats["averageRating"] > 4
