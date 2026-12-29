"""Schedule editing: the PATCH contract the console's Edit dialog depends on.

Guards three things that are easy to regress: that every editable field round-trips,
that a bad cron or a badly formatted window is refused with 422 rather than stored,
and that the list endpoint keeps exposing `window` and `next_fire` for the table.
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

EMAIL = "pol@patchforge.lab"
PASSWORD = "Policy-Edit-Passw0rd!"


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


@pytest.fixture()
def policy_id(client):
    name = f"sched-{uuid.uuid4().hex[:8]}"
    r = client.post("/api/v1/policies", json={"name": name, "cron": "0 2 * * 6"})
    assert r.status_code == 201, r.text[:300]
    return r.json()["id"]


def _row(client, pid):
    r = client.get("/api/v1/policies")
    assert r.status_code == 200
    return [p for p in r.json() if p["id"] == pid][0]


def test_every_editable_field_round_trips(client, policy_id):
    new_name = f"renamed-{uuid.uuid4().hex[:6]}"
    r = client.patch(f"/api/v1/policies/{policy_id}", json={
        "name": new_name,
        "cron": "30 20 * * 6",
        "security_only": False,
        "require_approval": False,
        "reboot_policy": "if-required",
        "window_start": "20:30",
        "window_end": "23:00",
        "group_id": None,
        "enabled": True,
    })
    assert r.status_code == 200, r.text[:300]
    row = _row(client, policy_id)
    assert row["name"] == new_name
    assert row["cron"] == "30 20 * * 6"
    assert row["security_only"] is False
    assert row["require_approval"] is False
    assert row["reboot_policy"] == "if-required"
    assert row["window"] == "20:30-23:00"
    assert row["next_fire"], "an enabled schedule must expose its next run"


def test_bad_cron_is_refused(client, policy_id):
    r = client.patch(f"/api/v1/policies/{policy_id}", json={"cron": "every saturday"})
    assert r.status_code == 422
    assert "cron" in str(r.json()["detail"]).lower()


def test_bad_window_format_is_refused(client, policy_id):
    for bad in ("7:00", "25:00", "noon"):
        r = client.patch(f"/api/v1/policies/{policy_id}", json={"window_start": bad})
        assert r.status_code == 422, f"{bad!r} should be rejected"


def test_disabling_clears_next_fire(client, policy_id):
    r = client.patch(f"/api/v1/policies/{policy_id}", json={"enabled": False})
    assert r.status_code == 200
    assert r.json()["next_fire"] is None
    assert _row(client, policy_id)["enabled"] is False


def test_rename_to_existing_name_is_refused(client, policy_id):
    other = f"sched-{uuid.uuid4().hex[:8]}"
    r = client.post("/api/v1/policies", json={"name": other, "cron": "0 4 * * 0"})
    assert r.status_code == 201
    r = client.patch(f"/api/v1/policies/{policy_id}", json={"name": other})
    assert r.status_code == 409
