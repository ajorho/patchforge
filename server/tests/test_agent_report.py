"""What a real host sends must fit the schema.

The regression pinned here: apt's origin label — "Ubuntu:24.04/noble-updates,
Ubuntu:24.04/noble-security [amd64]" — is 58 characters, and it used to be written
into ``host_packages.repo_id``, a ``String(36)`` column. SQLite ignores column
widths, Postgres does not, so every report from a host with pending updates failed
with 500 in production while all local tests stayed green. Three hosts sat silent
for hours with "report failed: 500 /api/v1/agent/report".

Two kinds of test follow: behaviour (the report is accepted and the origin lands in
the right column) and capacity (the column exists and is wide enough), because the
behavioural test alone cannot fail on SQLite.
"""
from __future__ import annotations

import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.db import SessionLocal, init_db
from app.main import app
from app.models import Host, HostPackage, Role, User
from app.security import hash_password

EMAIL = "agent-report@patchforge.lab"
PASSWORD = "Agent-Report-Passw0rd!"
LONG_ORIGIN = "Ubuntu:24.04/noble-updates, Ubuntu:24.04/noble-security [amd64]"

# Hosts created here are removed afterwards: a leftover unheld host makes
# test_host_hold's "every host is held, so the run refuses with 409" fail.
CREATED: list[str] = []


@pytest.fixture(autouse=True)
def _cleanup_hosts():
    yield
    with SessionLocal() as db:
        for hid in CREATED:
            row = db.get(Host, hid)
            if row is not None:
                db.delete(row)
        db.commit()
    CREATED.clear()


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
        assert r.status_code == 200, r.text[:200]
        c.headers.update({"authorization": f"Bearer {r.json()['access_token']}"})
        yield c


def _enrol_agent(client: TestClient) -> tuple[str, str]:
    """Create a host, enrol an agent, return (host_id, api_key)."""
    name = f"report-{uuid.uuid4().hex[:8]}"
    r = client.post("/api/v1/hosts", json={"hostname": name})
    assert r.status_code in (200, 201), r.text[:300]
    host_id = r.json()["id"]

    r = client.post(f"/api/v1/hosts/{host_id}/enroll-token")
    assert r.status_code == 200, r.text[:300]
    body = r.json()
    token = (body.get("enrollment_token") or body.get("token")
             or body.get("enroll_token") or body.get("command", ""))
    assert token, f"no token in {body}"

    r = client.post(
        "/api/v1/agent/enroll",
        json={"token": token, "host": {"hostname": name, "os_family": "deb",
                                       "os_version": "26.04", "arch": "amd64"}},
    )
    assert r.status_code == 200, r.text[:300]
    CREATED.append(host_id)
    return host_id, r.json()["api_key"]


def _report(client: TestClient, api_key: str, **host_overrides) -> "object":
    host = {"hostname": "report-host", "os_family": "deb", "os_version": "26.04",
            "kernel": "6.14.0-generic", "arch": "amd64", "agent_version": "0.2.4"}
    host.update(host_overrides)
    return client.post(
        "/api/v1/agent/report",
        headers={"authorization": f"Bearer {api_key}"},
        json={
            "host": host,
            "packages": [
                {"name": "sudo", "arch": "amd64",
                 "installed": "1.9.17p2-1ubuntu3.3", "available": "1.9.17p2-1ubuntu3.4",
                 "is_security": True, "repo": LONG_ORIGIN},
                # an installed package with no update: no origin, must still store
                {"name": "bash", "arch": "amd64", "installed": "5.2.21-2ubuntu4"},
            ],
            "repos": [],
        },
    )


def test_report_with_long_origin_is_accepted(client):
    host_id, key = _enrol_agent(client)
    r = _report(client, key)
    assert r.status_code == 200, r.text[:400]
    assert r.json()["packages"] == 2


def test_origin_is_stored_in_repo_origin_not_the_id_column(client):
    host_id, key = _enrol_agent(client)
    assert _report(client, key).status_code == 200
    with SessionLocal() as db:
        rows = db.execute(
            select(HostPackage).where(HostPackage.host_id == host_id)
        ).scalars().all()
        by_version = {row.installed_version: row for row in rows}
        updated = next(r for r in rows if r.available_version)
        assert updated.repo_origin == LONG_ORIGIN
        assert updated.repo_id is None, "repo_id is reserved for a real repository FK"
        assert updated.is_security is True
        assert len(by_version) == 2


def test_repo_origin_column_has_room_for_an_apt_label(client):
    """Capacity check: this is the assertion that would have failed at 36 chars."""
    width = HostPackage.__table__.c.repo_origin.type.length
    assert width is not None and width >= 160
    assert len(LONG_ORIGIN) < width


def test_overlong_hostname_is_clipped_not_rejected(client):
    _, key = _enrol_agent(client)
    r = _report(client, key, hostname="x" * 400)
    assert r.status_code == 200, r.text[:400]
    with SessionLocal() as db:
        host = db.execute(select(Host).where(Host.api_key_hash != "")).scalars().all()
        assert any(len(h.hostname) <= 255 for h in host)


def test_installed_only_package_has_no_available_version(client):
    host_id, key = _enrol_agent(client)
    assert _report(client, key).status_code == 200
    with SessionLocal() as db:
        rows = db.execute(
            select(HostPackage).where(HostPackage.host_id == host_id)
        ).scalars().all()
        bash = next(r for r in rows if r.installed_version.startswith("5.2.21"))
        assert bash.available_version is None
        assert bash.is_security is False
        assert bash.repo_origin == ""
