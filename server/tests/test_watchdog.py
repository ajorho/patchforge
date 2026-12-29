"""Watchdog: an abandoned run must end, not hang in `running` forever.

The symptom this prevents is "job running for 15 minutes and the live log shows
nothing" — the agent died or apt is blocked, and without a supervisor the job
sits there indefinitely with no error an operator can act on.
"""
from __future__ import annotations

import datetime as dt
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.db import SessionLocal, init_db
from app.main import app
from app.models import Host, PatchJob, Role, User
from app.security import hash_password
from app.services import scheduler

EMAIL = "watchdog@patchforge.lab"
PASSWORD = "Watchdog-Test-Passw0rd!"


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


def _running_job(minutes_silent: int) -> str:
    from app.models import utcnow

    tag = uuid.uuid4().hex[:8]
    with SessionLocal() as db:
        host = Host(hostname=f"wd-{tag}", os_family="deb")
        db.add(host)
        db.flush()
        started = utcnow() - dt.timedelta(minutes=minutes_silent)
        job = PatchJob(
            host_id=host.id, state="running", started_at=started,
            last_activity_at=started,
            plan=[{"name": "openssl", "from_version": "1", "to_version": "2", "is_security": True}],
        )
        db.add(job)
        db.commit()
        return job.id


def test_silent_run_is_failed(client):
    job_id = _running_job(30)
    client.get("/api/v1/scheduler")          # touch the API so the app is warm
    with SessionLocal() as db:
        reaped = scheduler.reap_stale(db)
    assert reaped >= 1

    body = client.get("/api/v1/jobs?limit=200").json()
    rows = body if isinstance(body, list) else body.get("jobs", [])
    row = [j for j in rows if j["id"] == job_id][0]
    assert row["state"] == "failed"
    assert row["failure_reason"]


def test_active_run_is_left_alone(client):
    job_id = _running_job(1)
    with SessionLocal() as db:
        scheduler.reap_stale(db)
    body = client.get("/api/v1/jobs?limit=200").json()
    rows = body if isinstance(body, list) else body.get("jobs", [])
    row = [j for j in rows if j["id"] == job_id][0]
    assert row["state"] == "running"


def test_abandonment_is_audited(client):
    _running_job(45)
    with SessionLocal() as db:
        scheduler.reap_stale(db)
    entries = client.get("/api/v1/audit?action=patch.job.abandoned").json()["entries"]
    assert entries, "the watchdog must leave an audit trail"
    assert entries[0]["severity"] in {"warn", "critical"}
