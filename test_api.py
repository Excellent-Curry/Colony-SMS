"""API tests: authentication, resident/occasion/template CRUD, run-now, logs."""
import pytest
from fastapi.testclient import TestClient

from app.main import app

PASSWORD = "test-password-123"


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


@pytest.fixture(scope="module")
def admin(client):
    assert client.post("/api/auth/login", json={"username": "admin", "password": PASSWORD}).status_code == 200
    return client


def test_api_requires_login():
    with TestClient(app) as anon:
        assert anon.get("/api/residents").status_code == 401
        assert anon.get("/api/dashboard").status_code == 401


def test_wrong_password_is_rejected(client):
    r = client.post("/api/auth/login", json={"username": "admin", "password": "nope"})
    assert r.status_code == 401


def test_resident_crud_with_occasions(admin):
    body = {"full_name": "Meena Iyer", "mobile_number": "98765 43210", "house_number": "C-4",
            "consent_status": True,
            "occasions": [{"occasion_type": "birthday", "occasion_day": 29, "occasion_month": 2}]}
    created = admin.post("/api/residents", json=body)
    assert created.status_code == 201
    data = created.json()
    assert data["mobile_number"] == "+919876543210" and len(data["occasions"]) == 1

    body["occasions"] = [{**data["occasions"][0]},
                         {"occasion_type": "anniversary", "occasion_day": 5, "occasion_month": 12}]
    updated = admin.put(f"/api/residents/{data['resident_id']}", json=body).json()
    assert len(updated["occasions"]) == 2

    dup = admin.post("/api/residents", json={**body, "full_name": "Someone Else", "occasions": None}).json()
    assert dup["shared_number"] is True            # duplicate mobile flagged, not blocked

    assert admin.post("/api/residents", json={**body, "mobile_number": "123"}).status_code == 422
    bad_date = {**body, "mobile_number": "9876543299",
                "occasions": [{"occasion_type": "birthday", "occasion_day": 31, "occasion_month": 4}]}
    assert admin.post("/api/residents", json=bad_date).status_code == 422

    assert admin.delete(f"/api/residents/{dup['resident_id']}").status_code == 200   # deactivate
    assert admin.get(f"/api/residents/{dup['resident_id']}").json()["is_active"] is False
    assert admin.delete(f"/api/residents/{dup['resident_id']}?permanent=true").status_code == 200
    assert admin.get(f"/api/residents/{dup['resident_id']}").status_code == 404


def test_template_validation_and_preview(admin):
    ok = admin.post("/api/templates/preview", json={"message_content": "Hi {name} from {colony_name}"})
    assert ok.json()["text"].startswith("Hi Asha Sharma")
    assert admin.post("/api/templates", json={"occasion_type": "birthday", "template_name": "x",
                                              "message_content": "Hello {bogus}"}).status_code == 422


def test_run_now_dry_run_then_real_in_simulation(admin):
    assert admin.post("/api/run-now", json={"dry_run": True}).json()["dry_run"] is True
    real = admin.post("/api/run-now", json={"dry_run": False}).json()
    assert "dispatch" in real
    assert admin.get("/api/logs").status_code == 200
    assert admin.get("/api/dashboard").json()["counts"]["residents_total"] >= 1


def test_settings_roundtrip_and_validation(admin):
    assert admin.put("/api/settings", json={"send_time": "08:30", "colony_name": "Rose Colony"}).json()["send_time"] == "08:30"
    assert admin.put("/api/settings", json={"send_time": "25:99"}).status_code == 422
    assert admin.put("/api/settings", json={"timezone": "Mars/Base"}).status_code == 422
