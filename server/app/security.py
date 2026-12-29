"""Authentication, authorisation and credential primitives.

Design notes
------------
* Passwords: Argon2id via argon2-cffi (memory-hard, no bcrypt 72-byte limit).
* Access tokens: short-lived JWTs carrying the permission set, so authorisation
  does not require a database round-trip on every request.
* Agent credentials: `pfa_<host_id>_<secret>`; the secret is 32 random bytes and
  stored only as SHA-256. The host id travels in the clear (it is not a secret)
  so lookups stay O(1) instead of scanning every host.
* All comparisons of secrets use hmac.compare_digest (constant time).
"""
from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import secrets
from dataclasses import dataclass

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerifyMismatchError, VerificationError
from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.orm import Session

from .config import settings
from .db import get_db
from .models import Host, Role, User, utcnow

_hasher = PasswordHasher(time_cost=3, memory_cost=65536, parallelism=2)
_bearer = HTTPBearer(auto_error=False)

# ---------------------------------------------------------------------------
# Permission catalogue. Keep in sync with docs/02-architecture.md §7.
# ---------------------------------------------------------------------------
PERMISSIONS: dict[str, tuple[str, ...]] = {
    "viewer": ("host:read", "patch:read", "repo:read", "audit:read", "report:read"),
    "operator": (
        "host:read", "host:write", "patch:read", "patch:request", "repo:read",
        "repo:sync", "audit:read", "report:read",
    ),
    "approver": (
        "host:read", "patch:read", "patch:request", "patch:approve", "repo:read",
        "repo:sync", "audit:read", "report:read",
    ),
    "admin": (
        "host:read", "host:write", "patch:read", "patch:request", "patch:approve",
        "patch:execute", "repo:read", "repo:write", "repo:sync", "repo:approve",
        "audit:read", "user:manage", "settings:manage", "report:read",
    ),
}


# ---------------------------------------------------------------------------
# Passwords
# ---------------------------------------------------------------------------
def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(password: str, hashed: str) -> bool:
    try:
        return _hasher.verify(hashed, password)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


def needs_rehash(hashed: str) -> bool:
    try:
        return _hasher.check_needs_rehash(hashed)
    except (InvalidHashError, VerificationError):
        return True


def password_policy_errors(password: str) -> list[str]:
    errs = []
    if len(password) < 12:
        errs.append("must be at least 12 characters")
    if password.lower() == password or password.upper() == password:
        errs.append("must mix upper and lower case")
    if not any(ch.isdigit() for ch in password):
        errs.append("must contain a digit")
    return errs


# ---------------------------------------------------------------------------
# Tokens
# ---------------------------------------------------------------------------
def create_access_token(user: User, permissions: tuple[str, ...]) -> str:
    now = dt.datetime.now(dt.timezone.utc)
    payload = {
        "sub": user.id,
        "email": user.email,
        "role": user.role.name if user.role else "",
        "perms": list(permissions),
        "iat": int(now.timestamp()),
        "exp": int((now + dt.timedelta(seconds=settings.access_token_ttl_s)).timestamp()),
        "typ": "access",
    }
    return jwt.encode(payload, settings.secret_key, algorithm=settings.jwt_algorithm)


def decode_token(token: str) -> dict:
    try:
        payload = jwt.decode(token, settings.secret_key, algorithms=[settings.jwt_algorithm])
    except jwt.ExpiredSignatureError as exc:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "token expired") from exc
    except jwt.InvalidTokenError as exc:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid token") from exc
    if payload.get("typ") != "access":
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "wrong token type")
    return payload


# ---------------------------------------------------------------------------
# Principal / dependencies
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Principal:
    id: str
    email: str
    role: str
    permissions: frozenset[str]
    ip: str = ""

    def can(self, permission: str) -> bool:
        return permission in self.permissions


def _client_ip(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for", "")
    if fwd:
        return fwd.split(",")[0].strip()[:63]
    return (request.client.host if request.client else "")[:63]


def get_principal(
    request: Request, creds: HTTPAuthorizationCredentials | None = Depends(_bearer)
) -> Principal:
    if creds is None or creds.scheme.lower() != "bearer":
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED, "missing bearer token",
            headers={"WWW-Authenticate": "Bearer"},
        )
    payload = decode_token(creds.credentials)
    principal = Principal(
        id=payload["sub"],
        email=payload.get("email", ""),
        role=payload.get("role", ""),
        permissions=frozenset(payload.get("perms", [])),
        ip=_client_ip(request),
    )
    # Every audit entry written during this request can now name the actor even
    # after the account is deleted, which is what an auditor needs.
    from . import audit as _audit

    _audit.set_context(
        actor_id=principal.id, actor_email=principal.email,
        actor_role=principal.role, actor_ip=principal.ip,
    )
    return principal


def require(*permissions: str):
    """Dependency factory: every listed permission is required."""

    def _dep(principal: Principal = Depends(get_principal)) -> Principal:
        missing = [p for p in permissions if p not in principal.permissions]
        if missing:
            raise HTTPException(
                status.HTTP_403_FORBIDDEN, f"missing permission: {', '.join(missing)}"
            )
        return principal

    return _dep


# ---------------------------------------------------------------------------
# Agent credentials
# ---------------------------------------------------------------------------
def new_agent_key(host_id: str) -> tuple[str, str]:
    secret = secrets.token_urlsafe(32)
    raw = f"pfa_{host_id}_{secret}"
    return raw, hash_agent_key(raw)


def hash_agent_key(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def get_current_host(
    request: Request,
    creds: HTTPAuthorizationCredentials | None = Depends(_bearer),
    db: Session = Depends(get_db),
) -> Host:
    if creds is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "missing agent credential")
    raw = creds.credentials
    parts = raw.split("_", 2)
    if len(parts) != 3 or parts[0] != "pfa":
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "malformed agent credential")
    host = db.get(Host, parts[1])
    if host is None or not host.api_key_hash:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "unknown host")
    if not hmac.compare_digest(hash_agent_key(raw), host.api_key_hash):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "bad agent credential")
    if host.api_key_hash and not host.last_seen_at:
        host.last_seen_at = utcnow()
    return host


def ensure_role(db: Session, name: str) -> Role:
    """Return the builtin role, keeping its permissions in step with the catalogue.

    Creating roles but never updating them means a permission added to PERMISSIONS
    can never reach an existing install — every route guarded by it 403s until the
    operator recreates the database. The catalogue is the source of truth, so a
    builtin role is reconciled on every startup.
    """
    role = db.execute(select(Role).where(Role.name == name)).scalar_one_or_none()
    wanted = list(PERMISSIONS[name])
    if role is None:
        role = Role(name=name, permissions=wanted, is_builtin=True)
        db.add(role)
        db.flush()
    elif sorted(role.permissions or []) != sorted(wanted):
        role.permissions = wanted
    return role
