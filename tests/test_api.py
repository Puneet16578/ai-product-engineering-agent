"""HTTP layer: input validation and error responses the web UI relies on."""
import pytest
from fastapi.testclient import TestClient

from app import main


@pytest.fixture
def client(platform, monkeypatch):
    monkeypatch.setattr(main, "_platform", platform)
    return TestClient(main.app)


def _new_case(client):
    r = client.post("/api/cases", json={"text": "The collection dashboard is showing incorrect numbers."},
                    headers={"X-User": "priya"})
    assert r.status_code == 200
    return r.json()["case"]["id"]


def test_unknown_user_is_401_not_500(client):
    r = client.get("/api/approvals", headers={"X-User": "nobody"})
    assert r.status_code == 401
    assert "unknown user" in r.json()["detail"]


@pytest.mark.parametrize("text", ["", "   ", "\n\t"])
def test_blank_case_text_rejected(client, text):
    r = client.post("/api/cases", json={"text": text}, headers={"X-User": "priya"})
    assert r.status_code == 422
    assert client.get("/api/cases").json() == []


def test_blank_message_rejected(client):
    cid = _new_case(client)
    before = len(client.get(f"/api/cases/{cid}").json()["messages"])
    r = client.post(f"/api/cases/{cid}/messages", json={"text": "  "}, headers={"X-User": "priya"})
    assert r.status_code == 422
    assert len(client.get(f"/api/cases/{cid}").json()["messages"]) == before


def test_blank_requirement_does_not_create_ledger_entry(client):
    cid = _new_case(client)
    r = client.post(f"/api/cases/{cid}/requirements", json={"statement": ""}, headers={"X-User": "kavya"})
    assert r.status_code == 422
    assert client.get(f"/api/cases/{cid}").json()["ledger"] == []


def test_override_needs_a_reason(client):
    cid = _new_case(client)
    r = client.post(f"/api/cases/{cid}/override", json={"type": "config", "reason": " "}, headers={"X-User": "dev"})
    assert r.status_code == 422


def test_text_is_stored_trimmed(client):
    r = client.post("/api/cases", json={"text": "  The collection dashboard is showing incorrect numbers.  "},
                    headers={"X-User": "priya"})
    first = r.json()["messages"][0]["text"]
    assert first == first.strip()


def test_index_served(client):
    r = client.get("/")
    assert r.status_code == 200 and "<!DOCTYPE html>" in r.text
