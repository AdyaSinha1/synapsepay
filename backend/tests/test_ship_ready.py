"""Ship-ready final gaps: dispute 403 when ADMIN_TOKEN unset, DATABASE_URL
honored at startup, psycopg driver conversion."""

import uuid

import pytest
from fastapi.testclient import TestClient

from app import config
from app.agent_simulator import CONTRACTS, ESCROWS, build_contract_from_scenario
from app.database import _database_url
from app.main import app
from app.models import EscrowRecord


@pytest.fixture()
def enforced_auth(monkeypatch):
    monkeypatch.setattr(config, "REQUIRE_AUTH", True)


def _register(client, role, prefix="u"):
    username = f"{prefix}-{uuid.uuid4().hex[:8]}"
    res = client.post("/api/auth/register", json={
        "username": username, "password": "longenough1", "role": role,
    })
    assert res.status_code == 201
    token = res.json()["token"]
    user_id = client.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"}).json()["user"]["id"]
    return username, {"Authorization": f"Bearer {token}"}, user_id


def _funded_contract(client, headers, title="ownership probe"):
    res = client.post("/api/contracts/create", headers=headers, json={
        "title": title,
        "bounty_value": 25.0,
        "test_code": (
            "def test_a():\n    assert True\ndef test_b():\n    assert True\n"
            "def test_c():\n    assert True\n"
        ),
        "run_now": False,
    })
    assert res.status_code == 200, res.text
    return res.json()["contract"]


def test_database_url_converts_to_psycopg_driver():
    from app import config as cfg

    original = cfg.DATABASE_URL
    try:
        cfg.DATABASE_URL = "postgres://u:p@host/db"
        assert _database_url() == "postgresql+psycopg://u:p@host/db"
        cfg.DATABASE_URL = "postgresql://u:p@host/db"
        assert _database_url() == "postgresql+psycopg://u:p@host/db"
        cfg.DATABASE_URL = "sqlite:///./x.db"
        assert _database_url() == "sqlite:///./x.db"
    finally:
        cfg.DATABASE_URL = original


def test_db_init_honors_database_url_over_sqlite_path(tmp_path, monkeypatch):
    from app import db

    marker_db = tmp_path / "marker.db"
    monkeypatch.setattr(config, "DATABASE_URL", f"sqlite:///{marker_db.as_posix()}")
    try:
        assert db.init() is True  # no path arg: DATABASE_URL must win
        db.save_contract({"id": "urlwins", "title": "url wins", "created_at": "now"})
        assert marker_db.exists(), "DATABASE_URL must be the active database"
    finally:
        db.close()


def test_resolve_dispute_403_when_admin_token_unset(enforced_auth, monkeypatch):
    monkeypatch.setattr(config, "ADMIN_TOKEN", "")
    with TestClient(app) as client:
        hirer_name, hirer, hirer_id = _register(client, "hirer", "h")
        contract = _funded_contract(client, hirer)
        cid = contract["id"]
        ESCROWS[cid] = EscrowRecord(
            contract_id=cid, order_id="ORD-D", authorization_id="AUTH-D",
            amount=25.0, status="AUTHORIZED", mode="simulated",
        )
        CONTRACTS[cid] = build_contract_from_scenario("A").model_copy(update={
            "id": cid, "state": "SUBMITTED", "hirer_id": hirer_id,
        })
        try:
            dispute = client.post(f"/api/contracts/{cid}/dispute", json={
                "reason": "tests look wrong",
            }, headers=hirer)
            assert dispute.status_code == 200
            assert CONTRACTS[cid].state == "DISPUTED"

            resolved = client.post(f"/api/maintenance/disputes/{cid}/resolve", json={
                "outcome": "proceed", "admin_token": "anything",
            }, headers=hirer)
            assert resolved.status_code == 403
            assert "ADMIN_TOKEN is not configured" in resolved.json()["detail"]
        finally:
            CONTRACTS.pop(cid, None)
            ESCROWS.pop(cid, None)


def test_resolve_dispute_403_when_token_wrong(enforced_auth, monkeypatch):
    monkeypatch.setattr(config, "ADMIN_TOKEN", "secret-token")
    with TestClient(app) as client:
        hirer_name, hirer, hirer_id = _register(client, "hirer", "h")
        contract = _funded_contract(client, hirer)
        cid = contract["id"]
        ESCROWS[cid] = EscrowRecord(
            contract_id=cid, order_id="ORD-D2", authorization_id="AUTH-D2",
            amount=25.0, status="AUTHORIZED", mode="simulated",
        )
        CONTRACTS[cid] = build_contract_from_scenario("A").model_copy(update={
            "id": cid, "state": "DISPUTED", "hirer_id": hirer_id,
        })
        try:
            resolved = client.post(f"/api/maintenance/disputes/{cid}/resolve", json={
                "outcome": "proceed", "admin_token": "wrong-token",
            }, headers=hirer)
            assert resolved.status_code == 403
            assert "admin token required" in resolved.json()["detail"]
        finally:
            CONTRACTS.pop(cid, None)
            ESCROWS.pop(cid, None)


def test_anonymous_scenario_demo_is_public(enforced_auth, monkeypatch):
    """The landing-page demo runs logged-out: scenario demos stay public under
    REQUIRE_AUTH=true (rate-limited per IP), while contract re-runs stay 401."""
    from app.main import app as fastapi_app
    from fastapi.testclient import TestClient as TC

    monkeypatch.setattr(config, "REQUIRE_AUTH", True)
    monkeypatch.setattr(config, "RATE_LIMIT_DEMO_PER_MINUTE", 1000)  # other tests share this IP's bucket
    with TC(fastapi_app) as client:
        res = client.post("/api/contracts/execute-demo", json={"scenario_id": "A"})
        assert res.status_code == 200, res.text
        assert res.json().get("evaluation", {}).get("decision") in ("CAPTURE", "VOID")

        denied = client.post("/api/contracts/execute-demo", json={"contract_id": "does-not-exist"})
        assert denied.status_code == 401
