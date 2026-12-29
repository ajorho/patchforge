"""Audit trail depth and schema evolution.

Two things are pinned here:

* adding columns to an existing database really works (`create_all` never alters a
  table, so without `sync_schema` a deployed database stays intact-but-broken);
* every entry actually carries who/what/where, and the hash chain still verifies
  over rows written before those fields existed.
"""
from __future__ import annotations

import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import inspect, select, text

from app import db as dbmod
from app.db import SessionLocal, init_db
from app.main import app
from app.models import Role, User
from app.security import hash_password

EMAIL = "audit@patchforge.lab"
PASSWORD = "Audit-Test-Passw0rd!"
NEW_COLUMNS = ["actor_email", "actor_role", "method", "path", "severity", "summary", "entity_label"]


@pytest.fixture(scope="module")
def client():
    init_db()
    with TestClient(app) as c:
        with SessionLocal() as db:
            role = db.execute(select(Role).where(Role.name == "admin")).scalar_one()
            user = db.execute(select(User).where(User.email == EMAIL)).scalar_one_or_none()
            if user is None:
                user = User(email=EMAIL, password_hash=hash_password(PASSWORD),
                            role_id=role.id, is_active=True)
                db.add(user)
            else:
                user.password_hash = hash_password(PASSWORD)
                user.is_active = True
            db.commit()
        r = c.post("/api/v1/auth/login", json={"email": EMAIL, "password": PASSWORD})
        token = r.json().get("access_token", "")
        assert token, r.text[:200]
        c.headers.update({"authorization": f"Bearer {token}"})
        yield c


def test_missing_columns_are_added_to_an_existing_table(tmp_path):
    """Runs on its own database: dropping a column destroys real values, which
    would break the hash chain of the shared test DB."""
    from sqlalchemy import create_engine

    from app.db import Base

    scratch = create_engine(f"sqlite:///{tmp_path}/old-schema.db")
    Base.metadata.create_all(bind=scratch)
    with scratch.begin() as conn:
        for name in NEW_COLUMNS:
            conn.execute(text(f'ALTER TABLE audit_log DROP COLUMN "{name}"'))
    have = {c["name"] for c in inspect(scratch).get_columns("audit_log")}
    assert not (set(NEW_COLUMNS) & have), "the simulation failed to remove the columns"

    added = dbmod.sync_schema(target=scratch)
    assert {f"audit_log.{c}" for c in NEW_COLUMNS} <= set(added), added

    have = {c["name"] for c in inspect(scratch).get_columns("audit_log")}
    assert set(NEW_COLUMNS) <= have

    # and it is idempotent: a second pass adds nothing
    assert dbmod.sync_schema(target=scratch) == []


def test_added_columns_are_readable_by_the_orm(client):
    r = client.get("/api/v1/audit?limit=5")
    assert r.status_code == 200, r.text[:300]


def test_entries_record_who_what_and_where(client):
    name = f"audit-host-{uuid.uuid4().hex[:6]}"
    r = client.post("/api/v1/hosts", json={"hostname": name})
    assert r.status_code == 201, r.text[:300]

    body = client.get("/api/v1/audit?q=" + name).json()
    entries = body["entries"]
    assert entries, "the host creation should have produced an audit entry"
    entry = entries[0]
    assert entry["actor_email"] == EMAIL
    assert entry["actor_role"] == "admin"
    assert entry["method"] == "POST"
    assert entry["path"] == "/api/v1/hosts"
    assert entry["summary"], "a human summary is required"
    assert entry["severity"] in {"info", "warn", "critical"}
    assert entry["entity"], "the affected entity should be named"


def test_severity_reflects_the_action(client):
    name = f"audit-policy-{uuid.uuid4().hex[:6]}"
    r = client.post("/api/v1/policies", json={"name": name, "cron": "0 6 * * 0"})
    pid = r.json()["id"]
    created = client.get("/api/v1/audit?q=" + name).json()["entries"][0]
    assert created["severity"] == "info"

    client.delete(f"/api/v1/policies/{pid}")
    deleted = [e for e in client.get("/api/v1/audit?q=" + name).json()["entries"]
               if e["action"] == "policy.deleted"]
    assert deleted and deleted[0]["severity"] == "warn"


def test_filters_narrow_the_trail(client):
    r = client.get("/api/v1/audit?action=host.&limit=200")
    assert r.status_code == 200
    assert all(e["action"].startswith("host.") for e in r.json()["entries"])

    r = client.get("/api/v1/audit?severity=warn&limit=200")
    assert all(e["severity"] == "warn" for e in r.json()["entries"])

    r = client.get("/api/v1/audit?actor=audit@patchforge.lab&limit=5")
    assert all(e["actor_email"] == EMAIL for e in r.json()["entries"])
    assert r.json()["total"] >= len(r.json()["entries"])


def test_before_and_after_are_kept(client):
    name = f"audit-edit-{uuid.uuid4().hex[:6]}"
    pid = client.post("/api/v1/policies", json={"name": name, "cron": "0 6 * * 0"}).json()["id"]
    client.patch(f"/api/v1/policies/{pid}", json={"cron": "0 7 * * 0"})
    entry = [e for e in client.get("/api/v1/audit?q=" + name).json()["entries"]
             if e["action"] == "policy.updated"][0]
    assert entry["before"]["cron"] == "0 6 * * 0"
    assert entry["after"]["cron"] == "0 7 * * 0"


def test_chain_still_verifies(client):
    r = client.get("/api/v1/audit/verify")
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True, body
    assert body["checked"] > 0
