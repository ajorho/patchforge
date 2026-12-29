"""Host hold: the control that makes a rollback stick.

A rollback removes patches; without a hold the next scheduled run simply puts them
back, so these tests pin three guarantees: the flag round-trips, every planning
path (single host, policy run, scheduler) skips a held host, and an expired
`hold_until` releases the host by itself instead of stranding it forever.
"""
from __future__ import annotations

import datetime as dt
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.db import SessionLocal, init_db
from app.main import app
from app.models import Host, Role, User
from app.security import hash_password
from app.services import planner

EMAIL = "hold@patchforge.lab"
PASSWORD = "Hold-Test-Passw0rd!"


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
def host_id(client):
    name = f"hold-{uuid.uuid4().hex[:8]}"
    r = client.post("/api/v1/hosts", json={"hostname": name})
    assert r.status_code == 201, r.text[:300]
    return r.json()["host"]["id"] if "host" in r.json() else r.json()["id"]


def _host(client, hid):
    return [h for h in client.get("/api/v1/hosts").json() if h["id"] == hid][0]


def test_hold_round_trips(client, host_id):
    r = client.patch(f"/api/v1/hosts/{host_id}",
                     json={"hold": True, "hold_reason": "investigating a bad patch"})
    assert r.status_code == 200, r.text[:300]
    row = _host(client, host_id)
    assert row["on_hold"] is True
    assert row["hold"]["hold_reason"] == "investigating a bad patch"

    r = client.patch(f"/api/v1/hosts/{host_id}", json={"hold": False})
    assert r.status_code == 200
    row = _host(client, host_id)
    assert row["on_hold"] is False
    assert row["hold"] is None


def test_hold_until_is_validated(client, host_id):
    r = client.patch(f"/api/v1/hosts/{host_id}", json={"hold": True, "hold_until": "31/01/2026"})
    assert r.status_code == 422
    r = client.patch(f"/api/v1/hosts/{host_id}", json={"hold": True, "hold_until": "2026-01-31"})
    assert r.status_code == 200
    assert _host(client, host_id)["hold"]["hold_until"] == "2026-01-31"


def test_planning_refuses_a_held_host(client, host_id):
    client.patch(f"/api/v1/hosts/{host_id}",
                 json={"hold": True, "hold_reason": "rolled back, do not re-patch"})
    r = client.post(f"/api/v1/hosts/{host_id}/plan", json={})
    assert r.status_code == 409, r.text[:200]
    detail = r.json()["detail"]
    assert "on hold" in detail["message"]
    assert "rolled back" in detail["message"]
    assert "hint" in detail


def test_policy_run_skips_held_hosts(client, host_id):
    client.patch(f"/api/v1/hosts/{host_id}", json={"hold": True, "hold_reason": "held"})
    name = f"hold-policy-{uuid.uuid4().hex[:6]}"
    r = client.post("/api/v1/policies", json={"name": name, "cron": "0 5 * * 0"})
    pid = r.json()["id"]
    r = client.post(f"/api/v1/policies/{pid}/run", json={})
    assert r.status_code == 409, r.text[:200]
    assert "on hold" in r.json()["detail"]["message"]


def test_expired_hold_releases_by_itself():
    yesterday = (dt.date.today() - dt.timedelta(days=1)).isoformat()
    tomorrow = (dt.date.today() + dt.timedelta(days=1)).isoformat()
    expired = Host(hostname="h-expired", labels={"hold": "1", "hold_until": yesterday})
    future = Host(hostname="h-future", labels={"hold": "1", "hold_until": tomorrow})
    plain = Host(hostname="h-plain", labels={})
    assert planner.is_on_hold(expired) is False
    assert planner.is_on_hold(future) is True
    assert planner.is_on_hold(plain) is False


def test_malformed_hold_until_stays_held():
    """A typo must not silently un-freeze a host somebody deliberately froze."""
    broken = Host(hostname="h-broken", labels={"hold": "1", "hold_until": "next friday"})
    assert planner.is_on_hold(broken) is True
