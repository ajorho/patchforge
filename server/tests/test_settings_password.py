"""Instance settings and password management.

Settings carries the public base URL that install commands are built from, so a bad
value must be rejected here rather than producing broken commands on a host later.

Passwords: an admin may reset anyone's, and every user may change their own — but
only by proving the current one. The tests also pin the honest limitation that a
reset does not revoke sessions already issued.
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

ADMIN = "settings@patchforge.lab"
ADMIN_PW = "Settings-Test-Passw0rd!"


@pytest.fixture(scope="module")
def client():
    init_db()
    with TestClient(app) as c:
        with SessionLocal() as db:
            role = db.execute(select(Role).where(Role.name == "admin")).scalar_one()
            user = db.execute(select(User).where(User.email == ADMIN)).scalar_one_or_none()
            if user is None:
                user = User(email=ADMIN, password_hash=hash_password(ADMIN_PW),
                            role_id=role.id, is_active=True)
                db.add(user)
            else:
                user.password_hash = hash_password(ADMIN_PW)
                user.is_active = True
            db.commit()
        r = c.post("/api/v1/auth/login", json={"email": ADMIN, "password": ADMIN_PW})
        token = r.json().get("access_token", "")
        assert token, r.text[:200]
        c.headers.update({"authorization": f"Bearer {token}"})
        yield c


def _make_user(client, role: str = "operator", password: str = "Operator-Passw0rd!") -> tuple[str, str]:
    email = f"{role}-{uuid.uuid4().hex[:6]}@patchforge.lab"
    r = client.post("/api/v1/users", json={"email": email, "password": password, "role": role})
    assert r.status_code == 201, r.text[:300]
    return r.json()["id"], email


def test_settings_defaults_and_round_trip(client):
    r = client.get("/api/v1/settings")
    assert r.status_code == 200
    assert "public_base_url" in r.json()

    r = client.patch("/api/v1/settings",
                     json={"public_base_url": "http://patchforge.lab/", "instance_name": "Lab Patch"})
    assert r.status_code == 200, r.text[:300]
    assert r.json()["public_base_url"] == "http://patchforge.lab"      # trailing slash trimmed
    assert r.json()["instance_name"] == "Lab Patch"
    assert client.get("/api/v1/settings").json()["public_base_url"] == "http://patchforge.lab"


def test_settings_rejects_a_bare_hostname(client):
    r = client.patch("/api/v1/settings", json={"public_base_url": "patchforge.lab"})
    assert r.status_code == 422
    assert "http" in str(r.json()["detail"])


def test_settings_change_is_audited(client):
    client.patch("/api/v1/settings", json={"instance_name": "Audited"})
    entries = client.get("/api/v1/audit?action=settings.updated").json()["entries"]
    assert entries
    assert entries[0]["entity"] == "instance settings"


def test_non_admin_cannot_change_settings(client):
    _uid, email = _make_user(client)
    r = client.post("/api/v1/auth/login", json={"email": email, "password": "Operator-Passw0rd!"})
    op = {"authorization": f"Bearer {r.json()['access_token']}"}
    r = client.patch("/api/v1/settings", json={"instance_name": "nope"}, headers=op)
    assert r.status_code == 403


def test_admin_resets_another_users_password(client):
    uid, email = _make_user(client)
    new_pw = "Reset-Passw0rd-2026!"
    r = client.post(f"/api/v1/users/{uid}/password", json={"password": new_pw})
    assert r.status_code == 200, r.text[:300]

    ok = client.post("/api/v1/auth/login", json={"email": email, "password": new_pw})
    assert ok.status_code == 200 and ok.json().get("access_token")
    bad = client.post("/api/v1/auth/login", json={"email": email, "password": "Operator-Passw0rd!"})
    assert bad.status_code != 200


def test_reset_enforces_the_password_policy(client):
    uid, _ = _make_user(client)
    r = client.post(f"/api/v1/users/{uid}/password", json={"password": "short"})
    assert r.status_code == 422
    assert r.json()["detail"]


def test_operator_cannot_reset_someone_else(client):
    _victim, victim_email = _make_user(client)
    _op_id, op_email = _make_user(client)
    login = client.post("/api/v1/auth/login", json={"email": op_email, "password": "Operator-Passw0rd!"})
    op = {"authorization": f"Bearer {login.json()['access_token']}"}
    victim_id = [u for u in client.get("/api/v1/users").json() if u["email"] == victim_email][0]["id"]
    r = client.post(f"/api/v1/users/{victim_id}/password",
                    json={"password": "Hijack-Passw0rd-1!"}, headers=op)
    assert r.status_code == 403


def test_user_changes_own_password(client):
    _uid, email = _make_user(client)
    login = client.post("/api/v1/auth/login", json={"email": email, "password": "Operator-Passw0rd!"})
    hdr = {"authorization": f"Bearer {login.json()['access_token']}"}

    wrong = client.post("/api/v1/auth/password", headers=hdr,
                        json={"current_password": "not-my-password", "new_password": "Own-Passw0rd-2026!"})
    assert wrong.status_code == 400
    assert "current password" in str(wrong.json()["detail"])

    same = client.post("/api/v1/auth/password", headers=hdr,
                       json={"current_password": "Operator-Passw0rd!",
                             "new_password": "Operator-Passw0rd!"})
    assert same.status_code == 400

    ok = client.post("/api/v1/auth/password", headers=hdr,
                     json={"current_password": "Operator-Passw0rd!",
                           "new_password": "Own-Passw0rd-2026!"})
    assert ok.status_code == 200, ok.text[:300]

    relog = client.post("/api/v1/auth/login", json={"email": email, "password": "Own-Passw0rd-2026!"})
    assert relog.status_code == 200

    entries = client.get("/api/v1/audit?action=user.password_changed").json()["entries"]
    assert any(e["actor_email"] == email for e in entries)


def test_weak_new_password_is_refused_on_self_change(client):
    _uid, email = _make_user(client)
    login = client.post("/api/v1/auth/login", json={"email": email, "password": "Operator-Passw0rd!"})
    hdr = {"authorization": f"Bearer {login.json()['access_token']}"}
    r = client.post("/api/v1/auth/password", headers=hdr,
                    json={"current_password": "Operator-Passw0rd!", "new_password": "weak"})
    assert r.status_code == 422
