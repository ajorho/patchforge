"""Rollback job generation: refusals and the swapped plan.

The agent-side downgrade itself is exercised by scripts/rollback-selftest.py,
which needs a real dpkg host. These tests pin the API contract that the console
depends on, so a rewrite of the endpoint cannot quietly start returning an
upgrade instead of a downgrade.
"""
from __future__ import annotations

import os
import uuid

os.environ.setdefault("PF_BOOTSTRAP_ADMIN", "rb@patchforge.lab")
os.environ.setdefault("PF_BOOTSTRAP_PASSWORD", "Rollback-Test-Passw0rd!")

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.db import SessionLocal, init_db  # noqa: E402
from app.main import app  # noqa: E402
from app.models import Host, PatchJob, Repository, Role, Snapshot, User  # noqa: E402
from app.security import hash_password  # noqa: E402
from sqlalchemy import select  # noqa: E402

EMAIL = "rb@patchforge.lab"
PASSWORD = "Rollback-Test-Passw0rd!"


@pytest.fixture(scope="module")
def client():
    """Sign in as a known admin, resetting the password so a leftover test DB
    from an earlier run cannot make this suite depend on run order."""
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
        assert token, f"login failed: {r.status_code} {r.text[:200]}"
        c.headers.update({"authorization": f"Bearer {token}"})
        yield c


@pytest.fixture()
def jobs():
    """A repo with two live snapshots, a host, and the three job shapes."""
    tag = uuid.uuid4().hex[:8]
    init_db()
    with SessionLocal() as db:
        repo = Repository(name=f"rb-{tag}", ecosystem="deb",
                          upstream_url="http://example.invalid/u", dist="noble",
                          publish_slug=f"rb-{tag}")
        db.add(repo)
        db.flush()
        s1 = Snapshot(repository_id=repo.id, seq=1, state="live")
        s2 = Snapshot(repository_id=repo.id, seq=2, state="live")
        db.add_all([s1, s2])
        host = Host(hostname=f"rb-host-{tag}", os_family="deb")
        db.add(host)
        db.flush()
        plan = [{"name": "openssl", "from_version": "3.0.13-0ubuntu3.4",
                 "to_version": "3.0.13-0ubuntu3.5", "is_security": True}]
        pinned = PatchJob(host_id=host.id, snapshot_id=s2.id, state="succeeded", plan=plan)
        unpinned = PatchJob(host_id=host.id, snapshot_id=None, state="succeeded", plan=plan)
        oldest = PatchJob(host_id=host.id, snapshot_id=s1.id, state="succeeded", plan=plan)
        db.add_all([pinned, unpinned, oldest])
        db.commit()
        out = {"pinned": pinned.id, "unpinned": unpinned.id, "oldest": oldest.id,
               "first_snapshot": s1.id, "host": host.id}
    return out


def test_unknown_job_is_refused(client):
    r = client.post("/api/v1/jobs/nope/rollback", json={})
    assert r.status_code == 404


def test_unpinned_job_rolls_back_without_a_snapshot(client, jobs):
    """proxy-cache repos never create snapshots, so this is the normal path."""
    r = client.post(f"/api/v1/jobs/{jobs['unpinned']}/rollback", json={})
    assert r.status_code == 201, r.text[:300]
    body = r.json()
    assert body["snapshot_id"] is None
    assert body["snapshot_pinned"] is False
    assert "not snapshot-pinned" in body["note"]
    assert body["plan"][0]["to_version"] == "3.0.13-0ubuntu3.4"
    assert body["plan"][0]["direction"] == "downgrade"


def test_oldest_snapshot_rolls_back_unpinned(client, jobs):
    r = client.post(f"/api/v1/jobs/{jobs['oldest']}/rollback", json={})
    assert r.status_code == 201, r.text[:300]
    body = r.json()
    assert body["snapshot_id"] is None and body["snapshot_pinned"] is False
    assert "No earlier snapshot" in body["note"]


def test_planless_job_is_refused(client, jobs):
    from app.db import SessionLocal
    from app.models import PatchJob

    with SessionLocal() as db:
        empty = PatchJob(host_id=jobs["host"], snapshot_id=None, state="failed", plan=[])
        db.add(empty)
        db.commit()
        empty_id = empty.id
    r = client.post(f"/api/v1/jobs/{empty_id}/rollback", json={})
    assert r.status_code == 409
    assert "no plan to reverse" in str(r.json()["detail"])


def test_rollback_swaps_versions_and_needs_approval(client, jobs):
    r = client.post(f"/api/v1/jobs/{jobs['pinned']}/rollback", json={})
    assert r.status_code == 201, r.text[:300]
    body = r.json()
    item = body["plan"][0]
    assert item["from_version"] == "3.0.13-0ubuntu3.5"
    assert item["to_version"] == "3.0.13-0ubuntu3.4"
    assert item["direction"] == "downgrade"
    assert body["snapshot_id"] == jobs["first_snapshot"]
    assert body["state"] == "pending_approval"
    assert body["id"] != jobs["pinned"], "the original job must not be reused"


def test_rollback_is_audited(client, jobs):
    client.post(f"/api/v1/jobs/{jobs['pinned']}/rollback", json={})
    r = client.get("/api/v1/audit?limit=50")
    entries = r.json() if isinstance(r.json(), list) else r.json().get("entries", [])
    assert "patch.job.rollback_created" in {e.get("action") for e in entries}
