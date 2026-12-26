"""Unit tests for the manage-offer / cancel-stand proxy (Airtable mocked)."""

import json
import os
import sys

import httpx
import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(__file__))

import main  # noqa: E402

TOKEN = "abc123def456ghi789jklmno"
RECORD_ID = "recTEST123"


def record(status="confirmed", notes="Bücher und Spielzeug", token=TOKEN):
    return {
        "id": RECORD_ID,
        "fields": {
            "Name": "Erika Musterfrau",
            "Address": "Musterstraße 1",
            "Email": "erika@example.com",
            "Phone": "089 123456",
            "Notes": notes,
            "Status": status,
            "ConfirmationToken": token,
            "RegistrationDate": "2026-03-01",
        },
    }


class FakeAirtable:
    def __init__(self):
        self.records = [record()]
        self.calls = []
        self.fail_status = None
        self.raise_network = False

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        if self.raise_network:
            raise httpx.ConnectError("boom", request=request)
        if self.fail_status:
            return httpx.Response(self.fail_status, json={"error": {"message": "secret upstream detail"}})
        if request.method == "GET":
            formula = request.url.params.get("filterByFormula", "")
            found = [r for r in self.records
                     if formula == '{ConfirmationToken}="' + r["fields"]["ConfirmationToken"] + '"']
            return httpx.Response(200, json={"records": found})
        if request.method == "PATCH":
            rid = request.url.path.rsplit("/", 1)[-1]
            body = json.loads(request.content)
            for r in self.records:
                if r["id"] == rid:
                    r["fields"].update(body["fields"])
                    return httpx.Response(200, json=r)
            return httpx.Response(404, json={})
        return httpx.Response(405, json={})

    @property
    def patches(self):
        return [c for c in self.calls if c.method == "PATCH"]


@pytest.fixture
def fake(monkeypatch):
    monkeypatch.setenv("AIRTABLE_API_KEY", "pat-test-key")
    monkeypatch.delenv("CANCELLED_STATUS", raising=False)
    fake = FakeAirtable()
    real_client = httpx.AsyncClient

    def factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(fake.handler)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(main.httpx, "AsyncClient", factory)
    return fake


@pytest.fixture
def client(fake):
    return TestClient(main.app, raise_server_exceptions=False)


def test_health(client):
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json() == {"ok": True, "status": "ok"}


def test_lookup_valid_token(client, fake):
    r = client.get("/manage-offer", params={"token": TOKEN})
    assert r.status_code == 200
    data = r.json()
    assert data["ok"] is True
    assert data["name"] == "Erika Musterfrau"
    assert data["address"] == "Musterstraße 1"
    assert data["offer"] == "Bücher und Spielzeug"
    assert data["status"] == "confirmed"
    assert data["cancelled"] is False
    assert data["editable"] is True
    # No sensitive fields leak.
    for key in ("Email", "Phone", "email", "phone", "ConfirmationToken", "token", "id"):
        assert key not in data
    assert TOKEN not in r.text
    assert fake.calls[0].headers["Authorization"] == "Bearer pat-test-key"


def test_lookup_missing_token(client, fake):
    r = client.get("/manage-offer")
    assert r.status_code == 400
    assert r.json()["ok"] is False
    assert fake.calls == []


@pytest.mark.parametrize("bad", ["short", 'abc"def1234567', "abc def 1234567", "x" * 65])
def test_lookup_malformed_token(client, fake, bad):
    r = client.get("/manage-offer", params={"token": bad})
    assert r.status_code == 400
    assert fake.calls == []


def test_lookup_unknown_token(client, fake):
    r = client.get("/manage-offer", params={"token": "zzzzzzzzzzzzzzzz"})
    assert r.status_code == 404
    assert r.json()["ok"] is False


def test_lookup_case_mismatch_rejected(client, fake):
    r = client.get("/manage-offer", params={"token": TOKEN.upper()})
    assert r.status_code == 404


def test_lookup_cancelled(client, fake):
    fake.records = [record(status="cancelled")]
    data = client.get("/manage-offer", params={"token": TOKEN}).json()
    assert data["cancelled"] is True
    assert data["editable"] is False


def test_update_offer_valid(client, fake):
    r = client.post("/manage-offer", json={"token": TOKEN, "offer": "  Kinderkleidung  "})
    assert r.status_code == 200
    assert r.json()["offer"] == "Kinderkleidung"
    assert fake.records[0]["fields"]["Notes"] == "Kinderkleidung"
    body = json.loads(fake.patches[0].content)
    assert body == {"fields": {"Notes": "Kinderkleidung"}}


def test_update_offer_patch_method(client, fake):
    r = client.patch("/manage-offer", json={"token": TOKEN, "notes": "Lampen"})
    assert r.status_code == 200
    assert fake.records[0]["fields"]["Notes"] == "Lampen"


def test_update_offer_empty(client, fake):
    for value in ("", "   ", None):
        r = client.post("/manage-offer", json={"token": TOKEN, "offer": value})
        assert r.status_code == 400
    r = client.post("/manage-offer", json={"token": TOKEN})
    assert r.status_code == 400
    assert fake.patches == []


def test_update_offer_too_long(client, fake):
    r = client.post("/manage-offer", json={"token": TOKEN, "offer": "a" * 501})
    assert r.status_code == 400
    assert fake.patches == []
    r = client.post("/manage-offer", json={"token": TOKEN, "offer": "a" * 500})
    assert r.status_code == 200


def test_update_offer_cancelled_stand(client, fake):
    fake.records = [record(status="cancelled")]
    r = client.post("/manage-offer", json={"token": TOKEN, "offer": "Neu"})
    assert r.status_code == 409
    assert fake.patches == []


def test_update_offer_unconfirmed(client, fake):
    fake.records = [record(status="new")]
    r = client.post("/manage-offer", json={"token": TOKEN, "offer": "Neu"})
    assert r.status_code == 403
    assert fake.patches == []


def test_update_offer_invalid_token(client, fake):
    r = client.post("/manage-offer", json={"token": "zzzzzzzzzzzzzzzz", "offer": "Neu"})
    assert r.status_code == 404
    assert fake.patches == []


def test_update_offer_invalid_json(client, fake):
    r = client.post("/manage-offer", content=b"not json", headers={"Content-Type": "application/json"})
    assert r.status_code == 400


def test_cancel_valid(client, fake):
    r = client.post("/cancel-stand", json={"token": TOKEN})
    assert r.status_code == 200
    data = r.json()
    assert data["ok"] is True
    assert data["already_cancelled"] is False
    assert data["status"] == "cancelled"
    assert data["cancelled"] is True
    assert fake.records[0]["fields"]["Status"] == "cancelled"
    assert json.loads(fake.patches[0].content) == {"fields": {"Status": "cancelled"}, "typecast": True}


def test_cancel_unconfirmed_allowed(client, fake):
    fake.records = [record(status="new")]
    r = client.post("/cancel-stand", json={"token": TOKEN})
    assert r.status_code == 200
    assert fake.records[0]["fields"]["Status"] == "cancelled"


def test_cancel_already_cancelled_idempotent(client, fake):
    fake.records = [record(status="cancelled")]
    r = client.post("/cancel-stand", json={"token": TOKEN})
    assert r.status_code == 200
    assert r.json()["already_cancelled"] is True
    assert fake.patches == []


def test_cancel_invalid_token(client, fake):
    r = client.post("/cancel-stand", json={"token": "zzzzzzzzzzzzzzzz"})
    assert r.status_code == 404
    r = client.post("/cancel-stand", json={})
    assert r.status_code == 400
    assert fake.patches == []


def test_airtable_error_on_lookup(client, fake):
    fake.fail_status = 500
    r = client.get("/manage-offer", params={"token": TOKEN})
    assert r.status_code == 502
    assert "secret upstream detail" not in r.text
    assert "pat-test-key" not in r.text


def test_airtable_error_on_update(client, fake):
    original = fake.handler

    def handler(request):
        if request.method == "PATCH":
            return httpx.Response(422, json={"error": "INVALID"})
        return original(request)

    fake.handler = handler
    # transport captured handler at client creation; patch via attribute used by closure
    r = client.post("/manage-offer", json={"token": TOKEN, "offer": "Neu"})
    assert r.status_code == 502


def test_airtable_network_error(client, fake):
    fake.raise_network = True
    r = client.post("/cancel-stand", json={"token": TOKEN})
    assert r.status_code == 502


def test_missing_api_key(client, fake, monkeypatch):
    monkeypatch.delenv("AIRTABLE_API_KEY", raising=False)
    r = client.get("/manage-offer", params={"token": TOKEN})
    assert r.status_code == 503


def test_cors_allowed_and_disallowed_origin(client):
    r = client.get("/health", headers={"Origin": "https://ottofloh.de"})
    assert r.headers.get("access-control-allow-origin") == "https://ottofloh.de"
    r = client.options("/manage-offer", headers={
        "Origin": "https://ottofloh.de",
        "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "content-type",
    })
    assert r.status_code == 200
    assert r.headers.get("access-control-allow-origin") == "https://ottofloh.de"
    r = client.get("/health", headers={"Origin": "https://evil.example"})
    assert "access-control-allow-origin" not in r.headers


def test_unknown_route(client):
    r = client.get("/nope")
    assert r.status_code == 404
    assert r.json() == {"ok": False, "error": "Nicht gefunden."}
