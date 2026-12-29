"""Group management and enrolment visibility.

Groups decide whether the two-person rule is armed, so editing them is a control
change, not cosmetic: deletion must refuse while anything still points at the group,
and a rename must not silently collide with another group.
"""
from __future__ import annotations

import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.db import SessionLocal, init_db
from app.main import app
from app.models import Role, User
from app.security import hash_password

EMAIL = "groups@patchforge.lab"
PASSWORD = "Groups-Test-Passw0rd!"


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
            db.commit()
        r = c.post("/api/v1/auth/login", json={"email": EMAIL, "password": PASSWORD})
        token = r.json().get("access_token", "")
        assert token, r.text[:200]
        c.headers.update({"authorization": f"Bearer {token}"})
        yield c


def _group(client, name: str | None = None, prod: bool = False) -> dict:
    name = name or f"grp-{uuid.uuid4().hex[:6]}"
    r = client.post("/api/v1/groups", json={"name": name, "description": "test", "is_production": prod})
    assert r.status_code == 201, r.text[:300]
    return r.json()


def test_create_and_read_back(client):
    g = _group(client, prod=True)
    rows = client.get("/api/v1/groups").json()
    row = [x for x in rows if x["id"] == g["id"]][0]
    assert row["name"] == g["name"]
    assert row["is_production"] is True
    assert row["description"] == "test"


def test_duplicate_name_is_refused(client):
    g = _group(client)
    r = client.post("/api/v1/groups", json={"name": g["name"]})
    assert r.status_code == 409
    assert "already exists" in str(r.json()["detail"])


def test_rename_and_gate_change(client):
    g = _group(client)
    new_name = f"renamed-{uuid.uuid4().hex[:6]}"
    r = client.patch(f"/api/v1/groups/{g['id']}",
                     json={"name": new_name, "is_production": True})
    assert r.status_code == 200, r.text[:300]
    row = [x for x in client.get("/api/v1/groups").json() if x["id"] == g["id"]][0]
    assert row["name"] == new_name and row["is_production"] is True


def test_rename_onto_an_existing_name_is_refused(client):
    first, second = _group(client), _group(client)
    r = client.patch(f"/api/v1/groups/{second['id']}", json={"name": first["name"]})
    assert r.status_code == 409


def test_empty_group_deletes(client):
    g = _group(client)
    r = client.delete(f"/api/v1/groups/{g['id']}")
    assert r.status_code == 200, r.text[:300]
    assert all(x["id"] != g["id"] for x in client.get("/api/v1/groups").json())


def test_group_with_hosts_cannot_be_deleted(client):
    g = _group(client)
    r = client.post("/api/v1/hosts", json={"hostname": f"grp-host-{uuid.uuid4().hex[:6]}",
                                          "group_id": g["id"]})
    assert r.status_code == 201, r.text[:300]
    r = client.delete(f"/api/v1/groups/{g['id']}")
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert "still has 1 host" in detail["message"]
    assert "hint" in detail


def test_group_referenced_by_a_schedule_cannot_be_deleted(client):
    g = _group(client)
    r = client.post("/api/v1/policies",
                    json={"name": f"pol-{uuid.uuid4().hex[:6]}", "cron": "0 3 * * 0",
                          "group_id": g["id"]})
    assert r.status_code == 201
    r = client.delete(f"/api/v1/groups/{g['id']}")
    assert r.status_code == 409
    assert "schedule" in r.json()["detail"]["message"]


def test_enrolments_list_a_pending_token(client):
    g = _group(client)
    host = f"enrol-{uuid.uuid4().hex[:6]}"
    r = client.post("/api/v1/hosts", json={"hostname": host, "group_id": g["id"]})
    assert r.status_code == 201, r.text[:300]

    rows = client.get("/api/v1/enrolments").json()
    row = [x for x in rows if x["host"] == host][0]
    assert row["group"] == g["name"]
    assert 0 < row["seconds_left"] <= 15 * 60
