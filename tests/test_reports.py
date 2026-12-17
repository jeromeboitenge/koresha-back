import csv
import io

from conftest import API


def test_report_figures(client, admin, customer):
    assert client.get(f"{API}/admin/reports", headers=customer).status_code == 403
    r = client.get(f"{API}/admin/reports", headers=admin, params={"days": 365})
    assert r.status_code == 200, r.text
    report = r.json()
    assert report["days"] == 365 and report["requests"] >= report["completed"] > 0
    assert 0 <= report["completionRate"] <= 100 and report["platformFees"] <= report["grossVolume"]
    assert report["technicians"] and {"slug", "completed", "gross", "averageAcceptHours"} <= set(report["technicians"][0])
    grosses = [t["gross"] for t in report["technicians"]]
    assert grosses == sorted(grosses, reverse=True)
    assert client.get(f"{API}/admin/reports", headers=admin, params={"days": 3}).status_code == 422


def test_csv_exports(client, admin, customer):
    for kind in ("requests", "users", "payouts", "payments", "disputes"):
        r = client.get(f"{API}/admin/reports/export/{kind}.csv", headers=admin)
        assert r.status_code == 200, kind
        assert r.headers["content-type"].startswith("text/csv") and f"koresha-{kind}-" in r.headers["content-disposition"]
        rows = list(csv.reader(io.StringIO(r.content.decode("utf-8-sig"))))
        assert rows[0][0] in ("Code", "Name")
    users = list(csv.reader(io.StringIO(client.get(f"{API}/admin/reports/export/users.csv", headers=admin).content.decode("utf-8-sig"))))
    assert any(row[1] == "jordan.ellis@demo.koresha" for row in users[1:])
    assert client.get(f"{API}/admin/reports/export/secrets.csv", headers=admin).status_code == 404
    assert client.get(f"{API}/admin/reports/export/users.csv", headers=customer).status_code == 403


def test_csv_cells_cannot_run_formulas():
    from app.api.reports import _safe

    assert _safe("=HYPERLINK(1)") == "'=HYPERLINK(1)" and _safe("+250") == "'+250" and _safe("Kigali") == "Kigali"
