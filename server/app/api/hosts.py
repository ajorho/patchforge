"""Host inventory, enrollment and the agent-facing endpoints."""
from __future__ import annotations

import datetime as dt
import secrets
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from .. import audit
from ..config import settings
from ..db import get_db
from ..services import planner
from ..models import (
    EnrollmentToken,
    Host,
    HostGroup,
    HostPackage,
    HostRepoBinding,
    Package,
    PatchJob,
    PatchPolicy,
    utcnow,
)
from ..security import (
    Principal,
    get_current_host,
    hash_agent_key,
    new_agent_key,
    require,
)
from ..versioning import is_newer

router = APIRouter(prefix="/api/v1", tags=["hosts"])

PKG_NAME_RE = r"^[a-z0-9][a-z0-9+.\-_]{0,127}$"


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------
class GroupIn(BaseModel):
    name: str = Field(min_length=2, max_length=128)
    description: str = ""
    parent_id: str | None = None
    is_production: bool = False


class HostIn(BaseModel):
    hostname: str = Field(min_length=1, max_length=255)
    group_id: str | None = None
    labels: dict[str, str] = Field(default_factory=dict)


class PackageIn(BaseModel):
    name: str = Field(pattern=PKG_NAME_RE)
    arch: str = Field(default="", max_length=32)
    installed: str = Field(default="", max_length=255)
    available: str | None = Field(default=None, max_length=255)
    is_security: bool = False
    repo: str = ""


class HostInfoIn(BaseModel):
    # Bounded, not clipped, at the edge: a malformed hostname must not make every
    # report fail validation forever, but it must not be unbounded either. The handler
    # trims to the column width (255) before writing.
    hostname: str = Field(min_length=1, max_length=512)
    fqdn: str = ""
    os_family: str = Field(default="unknown", pattern="^(deb|rpm|apk|unknown)$")
    os_version: str = ""
    kernel: str = ""
    arch: str = ""
    agent_version: str = ""
    reboot_required: bool = False
    pkg_health: str = ""


class ReportIn(BaseModel):
    host: HostInfoIn
    packages: list[PackageIn] = Field(default_factory=list)
    repos: list[dict[str, Any]] = Field(default_factory=list)


class EnrollIn(BaseModel):
    token: str = Field(min_length=16, max_length=256)
    host: HostInfoIn


# ---------------------------------------------------------------------------
# Groups
# ---------------------------------------------------------------------------
@router.get("/groups")
def list_groups(
    _: Principal = Depends(require("host:read")), db: Session = Depends(get_db)
) -> list[dict]:
    rows = db.execute(select(HostGroup).order_by(HostGroup.name)).scalars().all()
    counts = dict(
        db.execute(select(Host.group_id, func.count(Host.id)).group_by(Host.group_id)).all()
    )
    return [
        {
            "id": g.id,
            "name": g.name,
            "parent_id": g.parent_id,
            "description": g.description,
            "is_production": g.is_production,
            "hosts": counts.get(g.id, 0),
        }
        for g in rows
    ]


@router.post("/groups", status_code=status.HTTP_201_CREATED)
def create_group(
    payload: GroupIn,
    principal: Principal = Depends(require("host:write")),
    db: Session = Depends(get_db),
) -> dict:
    if db.execute(select(HostGroup).where(HostGroup.name == payload.name)).scalar_one_or_none():
        raise HTTPException(status.HTTP_409_CONFLICT, "group name already exists")
    group = HostGroup(**payload.model_dump())
    db.add(group)
    db.flush()
    audit.record(
        db, action="group.created", object_type="host_group", object_id=group.id,
        actor_id=principal.id, actor_ip=principal.ip, after=payload.model_dump(),
    )
    db.commit()
    return {"id": group.id, "name": group.name}


# ---------------------------------------------------------------------------
# Hosts
# ---------------------------------------------------------------------------
class GroupPatch(BaseModel):
    name: str | None = Field(default=None, min_length=2, max_length=128)
    description: str | None = None
    is_production: bool | None = None


@router.patch("/groups/{group_id}")
def update_group(
    group_id: str,
    payload: GroupPatch,
    principal: Principal = Depends(require("host:write")),
    db: Session = Depends(get_db),
) -> dict:
    """Edit group attributes — notably the production flag that arms the two-person rule."""
    group = db.get(HostGroup, group_id)
    if group is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "group not found")
    before = {"name": group.name, "description": group.description,
              "is_production": group.is_production}
    if payload.name is not None and payload.name != group.name:
        clash = db.execute(
            select(HostGroup).where(HostGroup.name == payload.name)
        ).scalar_one_or_none()
        if clash is not None:
            raise HTTPException(status.HTTP_409_CONFLICT, "group name already exists")
        group.name = payload.name
    if payload.description is not None:
        group.description = payload.description[:2000]
    if payload.is_production is not None:
        group.is_production = payload.is_production
    audit.record(
        db, action="group.updated", object_type="host_group", object_id=group.id,
        actor_id=principal.id, actor_ip=principal.ip, before=before,
        after={"name": group.name, "description": group.description,
               "is_production": group.is_production},
        entity_label=group.name,
    )
    db.commit()
    return {
        "id": group.id, "name": group.name, "description": group.description,
        "is_production": group.is_production, "parent_id": group.parent_id,
    }


@router.delete("/groups/{group_id}")
def delete_group(
    group_id: str,
    principal: Principal = Depends(require("host:write")),
    db: Session = Depends(get_db),
) -> dict:
    """Delete an empty group. Refuses while hosts or schedules still reference it:
    silently orphaning either would change what a schedule patches."""
    group = db.get(HostGroup, group_id)
    if group is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "group not found")
    hosts_in = db.execute(
        select(func.count()).select_from(Host).where(Host.group_id == group_id)
    ).scalar() or 0
    policies = db.execute(
        select(func.count()).select_from(PatchPolicy).where(PatchPolicy.group_id == group_id)
    ).scalar() or 0
    if hosts_in or policies:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            {
                "message": f"'{group.name}' still has {hosts_in} host(s) and {policies} schedule(s)",
                "hint": "Move the hosts to another group and repoint the schedules first.",
            },
        )
    name = group.name
    db.delete(group)
    audit.record(
        db, action="group.deleted", object_type="host_group", object_id=group_id,
        actor_id=principal.id, actor_ip=principal.ip, before={"name": name},
        entity_label=name,
    )
    db.commit()
    return {"deleted": group_id, "name": name}


@router.get("/enrolments")
def list_enrolments(
    _: Principal = Depends(require("host:read")), db: Session = Depends(get_db)
) -> list[dict]:
    """Outstanding enrolment tokens — what is waiting for a host to call home."""
    now = utcnow()
    rows = db.execute(
        select(EnrollmentToken, Host)
        .join(Host, EnrollmentToken.host_id == Host.id)
        .where(EnrollmentToken.used_at.is_(None), EnrollmentToken.expires_at > now)
        .order_by(EnrollmentToken.expires_at.asc())
    ).all()
    return [
        {
            "host": host.hostname,
            "host_id": host.id,
            "group": host.group.name if host.group else None,
            "expires_at": token.expires_at.isoformat(),
            "seconds_left": int((token.expires_at - now).total_seconds()),
        }
        for token, host in rows
    ]


@router.get("/hosts")
def list_hosts(
    _: Principal = Depends(require("host:read")),
    db: Session = Depends(get_db),
    group_id: str | None = None,
    q: str | None = None,
) -> list[dict]:
    stmt = select(Host).order_by(Host.hostname)
    if group_id:
        stmt = stmt.where(Host.group_id == group_id)
    if q:
        stmt = stmt.where(Host.hostname.ilike(f"%{q}%"))
    hosts = db.execute(stmt).scalars().all()

    installed = dict(
        db.execute(
            select(HostPackage.host_id, func.count(HostPackage.package_id))
            .group_by(HostPackage.host_id)
        ).all()
    )
    updates = dict(
        db.execute(
            select(HostPackage.host_id, func.count(HostPackage.package_id))
            .where(HostPackage.available_version.is_not(None))
            .group_by(HostPackage.host_id)
        ).all()
    )
    security = dict(
        db.execute(
            select(HostPackage.host_id, func.count(HostPackage.package_id))
            .where(HostPackage.is_security.is_(True), HostPackage.available_version.is_not(None))
            .group_by(HostPackage.host_id)
        ).all()
    )
    now = utcnow()
    out = []
    for h in hosts:
        out.append(
            {
                "id": h.id,
                "hostname": h.hostname,
                "os": f"{h.os_family} {h.os_version}".strip(),
                "os_family": h.os_family,
                "kernel": h.kernel,
                "arch": h.arch,
                "group": h.group.name if h.group else None,
                "group_id": h.group_id,
                "agent_version": h.agent_version,
                "reboot_required": h.reboot_required,
                "last_seen_at": h.last_seen_at.isoformat() if h.last_seen_at else None,
                "stale": (h.last_seen_at is None) or ((now - h.last_seen_at) > dt.timedelta(hours=2)),
                "installed": installed.get(h.id, 0),
                "updates": updates.get(h.id, 0),
                "security_updates": security.get(h.id, 0),
                "labels": h.labels or {},
                "on_hold": planner.is_on_hold(h),
                "hold": {
                    k: (h.labels or {})[k]
                    for k in ("hold", "hold_reason", "hold_until")
                    if (h.labels or {}).get(k)
                } or None,
            }
        )
    return out


@router.post("/hosts", status_code=status.HTTP_201_CREATED)
def create_host(
    payload: HostIn,
    request: Request,
    principal: Principal = Depends(require("host:write")),
    db: Session = Depends(get_db),
) -> dict:
    if payload.group_id and db.get(HostGroup, payload.group_id) is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "unknown group_id")
    host = Host(hostname=payload.hostname, group_id=payload.group_id, labels=payload.labels)
    db.add(host)
    db.flush()

    token = secrets.token_urlsafe(32)
    db.add(
        EnrollmentToken(
            host_id=host.id,
            token_hash=hash_agent_key(token),
            expires_at=utcnow() + dt.timedelta(seconds=settings.enrollment_token_ttl_s),
            created_by=principal.id,
            created_ip=principal.ip,
        )
    )
    audit.record(
        db, action="host.created", object_type="host", object_id=host.id,
        actor_id=principal.id, actor_ip=principal.ip, after={"hostname": host.hostname},
    )
    db.commit()

    base = settings.repo_public_base.rsplit("/repo", 1)[0]
    return {
        "id": host.id,
        "enrollment_token": token,
        "expires_in": settings.enrollment_token_ttl_s,
        # One-liner the operator pastes on the target host (root).
        "install_command": (
            f"curl -fsSL {base}/install.sh | PF_SERVER={base} PF_TOKEN={token} bash"
        ),
    }


@router.get("/hosts/{host_id}")
def get_host(
    host_id: str,
    _: Principal = Depends(require("host:read")),
    db: Session = Depends(get_db),
) -> dict:
    host = db.get(Host, host_id)
    if host is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "host not found")
    pkgs = db.execute(
        select(HostPackage).where(HostPackage.host_id == host.id).order_by(HostPackage.package_id)
    ).scalars().all()
    items = []
    for hp in pkgs:
        items.append(
            {
                "name": hp.package.name,
                "arch": hp.package.arch,
                "installed": hp.installed_version,
                "available": hp.available_version,
                "needs_update": bool(hp.available_version)
                and is_newer(hp.available_version, hp.installed_version, host.os_family),
                "is_security": hp.is_security,
                "repo": hp.repo_id,
            }
        )
    items.sort(key=lambda x: (not x["needs_update"], not x["is_security"], x["name"]))
    return {
        "id": host.id,
        "hostname": host.hostname,
        "os": f"{host.os_family} {host.os_version}".strip(),
        "kernel": host.kernel,
        "arch": host.arch,
        "agent_version": host.agent_version,
        "reboot_required": host.reboot_required,
        "last_seen_at": host.last_seen_at.isoformat() if host.last_seen_at else None,
        "group": host.group.name if host.group else None,
        "labels": host.labels or {},
        "packages": items,
    }


@router.post("/hosts/{host_id}/enroll-token")
def issue_enrollment_token(
    host_id: str,
    principal: Principal = Depends(require("host:write")),
    db: Session = Depends(get_db),
) -> dict:
    host = db.get(Host, host_id)
    if host is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "host not found")
    token = secrets.token_urlsafe(32)
    db.add(
        EnrollmentToken(
            host_id=host.id,
            token_hash=hash_agent_key(token),
            expires_at=utcnow() + dt.timedelta(seconds=settings.enrollment_token_ttl_s),
            created_by=principal.id,
            created_ip=principal.ip,
        )
    )
    audit.record(
        db, action="host.enroll_token.issued", object_type="host", object_id=host.id,
        actor_id=principal.id, actor_ip=principal.ip,
    )
    db.commit()
    return {"enrollment_token": token, "expires_in": settings.enrollment_token_ttl_s}


# ---------------------------------------------------------------------------
# Host administration (operator-facing)
# ---------------------------------------------------------------------------
class HostPatch(BaseModel):
    alias: str | None = Field(default=None, max_length=64)
    group_id: str | None = None
    # hold freezes patching for this host: plans and scheduled runs skip it
    hold: bool | None = None
    hold_reason: str | None = Field(default=None, max_length=200)
    hold_until: str | None = Field(default=None, max_length=10)   # YYYY-MM-DD


def _mark_refresh(host: Host) -> str:
    labels = dict(host.labels or {})
    stamp = utcnow().isoformat()
    labels["refresh"] = stamp
    host.labels = labels
    return stamp


@router.patch("/hosts/{host_id}")
def update_host(
    host_id: str,
    payload: HostPatch,
    principal: Principal = Depends(require("host:write")),
    db: Session = Depends(get_db),
) -> dict:
    """Rename a host for display, or move it between groups.

    The alias lives in labels rather than hostname, because the agent overwrites
    hostname on every report — an operator's label would silently revert.
    """
    host = db.get(Host, host_id)
    if host is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "host not found")

    changed: dict[str, Any] = {}
    if payload.alias is not None:
        labels = dict(host.labels or {})
        alias = payload.alias.strip()
        if alias:
            labels["alias"] = alias[:64]
        else:
            labels.pop("alias", None)
        host.labels = labels
        changed["alias"] = alias

    if "group_id" in payload.model_fields_set:
        gid = payload.group_id or None
        if gid and db.get(HostGroup, gid) is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "group not found")
        host.group_id = gid
        changed["group_id"] = gid

    if payload.hold is not None:
        labels = dict(host.labels or {})
        if payload.hold:
            until = (payload.hold_until or "").strip()
            if until:
                try:
                    dt.date.fromisoformat(until)
                except ValueError:
                    raise HTTPException(
                        status.HTTP_422_UNPROCESSABLE_ENTITY,
                        "hold_until must be a date like 2026-01-31",
                    ) from None
            labels["hold"] = "1"
            labels["hold_reason"] = (payload.hold_reason or "").strip()[:200]
            if until:
                labels["hold_until"] = until
            else:
                labels.pop("hold_until", None)
            changed["hold"] = True
        else:
            labels.pop("hold", None)
            labels.pop("hold_reason", None)
            labels.pop("hold_until", None)
            changed["hold"] = False
        host.labels = labels
        changed["hold_reason"] = (host.labels or {}).get("hold_reason", "")
        changed["hold_until"] = (host.labels or {}).get("hold_until", "")

    audit.record(
        db, action="host.updated", object_type="host", object_id=host.id,
        actor_id=principal.id, actor_ip=principal.ip, after=changed,
    )
    db.commit()
    return {"id": host.id, "name": host.hostname, **changed}


@router.delete("/hosts/{host_id}")
def delete_host(
    host_id: str,
    force: bool = False,
    principal: Principal = Depends(require("host:write")),
    db: Session = Depends(get_db),
) -> dict:
    """Remove a host and everything recorded about it.

    Refused while a job is in flight: deleting the record mid-run would leave the
    agent applying a plan nobody can see. The audit entry keeps the hostname and
    the number of jobs removed, so the deletion itself stays traceable.
    """
    host = db.get(Host, host_id)
    if host is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "host not found")

    active = db.scalar(
        select(func.count()).select_from(PatchJob).where(
            PatchJob.host_id == host_id,
            PatchJob.state.in_(("pending_approval", "approved", "running")),
        )
    ) or 0
    if active and not force:
        blocking = db.execute(
            select(PatchJob.id, PatchJob.state, PatchJob.created_at)
            .where(
                PatchJob.host_id == host_id,
                PatchJob.state.in_(("pending_approval", "approved", "running")),
            )
            .order_by(PatchJob.created_at.desc())
            .limit(20)
        ).all()
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail={
                "message": f"{active} job(s) still attached to this host",
                "blocked_by": [
                    {
                        "id": row[0],
                        "state": row[1],
                        "created_at": row[2].isoformat() if row[2] else None,
                    }
                    for row in blocking
                ],
                "hint": "cancel them first, or delete with ?force=true",
            },
        )
    cancelled = 0
    if active:
        # force: close the open jobs so nothing is left pointing at a host that
        # no longer exists. `running` cannot be interrupted mid-transaction, so
        # it is marked cancelled and the agent's result will land as a no-op.
        cancelled = active
        db.execute(
            update(PatchJob)
            .where(
                PatchJob.host_id == host_id,
                PatchJob.state.in_(("pending_approval", "approved", "running")),
            )
            .values(
                state="cancelled",
                finished_at=utcnow(),
                failure_reason="host deleted by operator",
            )
        )
        db.flush()

    jobs = db.scalar(
        select(func.count()).select_from(PatchJob).where(PatchJob.host_id == host_id)
    ) or 0
    hostname = host.hostname

    # Explicit child cleanup: SQLite does not enforce FK cascades unless the
    # pragma is on for every connection, so never rely on it for a destructive path.
    db.execute(delete(HostPackage).where(HostPackage.host_id == host_id))
    db.execute(delete(PatchJob).where(PatchJob.host_id == host_id))
    db.execute(delete(EnrollmentToken).where(EnrollmentToken.host_id == host_id))
    db.execute(delete(HostRepoBinding).where(HostRepoBinding.host_id == host_id))
    db.delete(host)

    audit.record(
        db, action="host.deleted", object_type="host", object_id=host_id,
        actor_id=principal.id, actor_ip=principal.ip,
        before={"hostname": hostname, "jobs_removed": jobs, "jobs_cancelled": cancelled},
    )
    db.commit()
    return {
        "deleted": host_id,
        "hostname": hostname,
        "jobs_removed": jobs,
        "jobs_cancelled": cancelled,
    }


@router.post("/hosts/refresh-all")
def refresh_all_hosts(
    principal: Principal = Depends(require("host:write")),
    db: Session = Depends(get_db),
) -> dict:
    hosts = db.execute(select(Host)).scalars().all()
    stamp = ""
    for host in hosts:
        stamp = _mark_refresh(host)
    audit.record(
        db, action="host.refresh_requested", object_type="host", object_id="*",
        actor_id=principal.id, actor_ip=principal.ip, after={"hosts": len(hosts)},
    )
    db.commit()
    return {"requested": len(hosts), "requested_at": stamp}


@router.post("/hosts/{host_id}/refresh")
def refresh_host(
    host_id: str,
    principal: Principal = Depends(require("host:write")),
    db: Session = Depends(get_db),
) -> dict:
    """Ask one agent to re-report its inventory now instead of on its hourly cycle."""
    host = db.get(Host, host_id)
    if host is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "host not found")
    stamp = _mark_refresh(host)
    audit.record(
        db, action="host.refresh_requested", object_type="host", object_id=host.id,
        actor_id=principal.id, actor_ip=principal.ip,
    )
    db.commit()
    return {
        "ok": True,
        "requested_at": stamp,
        "hint": "the agent reports on its next poll (within 60 s)",
    }


# ---------------------------------------------------------------------------
# Agent endpoints (authenticated by enrollment token, then per-host API key)
# ---------------------------------------------------------------------------
@router.post("/agent/enroll")
def agent_enroll(payload: EnrollIn, request: Request, db: Session = Depends(get_db)) -> dict:
    token_hash = hash_agent_key(payload.token)
    row = db.execute(
        select(EnrollmentToken).where(EnrollmentToken.token_hash == token_hash)
    ).scalar_one_or_none()
    if row is None:
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            "unknown enrollment token — it was never issued, or was mistyped",
        )
    if row.used_at is not None:
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            "enrollment token already used — tokens are single-use, issue a new one",
        )
    if row.expires_at < utcnow():
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            "enrollment token expired — tokens last 15 minutes, issue a new one",
        )

    host = db.get(Host, row.host_id)
    if host is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "host record missing")

    raw_key, key_hash = new_agent_key(host.id)
    host.api_key_hash = key_hash
    host.hostname = payload.host.hostname
    host.fqdn = payload.host.fqdn
    host.os_family = payload.host.os_family
    host.os_version = payload.host.os_version
    host.kernel = payload.host.kernel
    host.arch = payload.host.arch
    host.agent_version = payload.host.agent_version
    host.last_seen_at = utcnow()
    row.used_at = utcnow()

    audit.record(
        db, action="agent.enrolled", object_type="host", object_id=host.id,
        actor_ip=(request.client.host if request.client else ""),
        after={"hostname": host.hostname, "os": host.os_family},
    )
    db.commit()
    return {"host_id": host.id, "api_key": raw_key}


def _clip(value: str | None, limit: int) -> str:
    """Trim to the column width.

    Agents report whatever the host says — hostnames from DHCP, kernel strings,
    apt origin labels. Every one of those columns is bounded, and Postgres raises
    where SQLite does not, so clipping here is what keeps an odd hostname from
    turning every report into a 500.
    """
    return (value or "")[:limit]


@router.post("/agent/report")
def agent_report(
    payload: ReportIn,
    host: Host = Depends(get_current_host),
    db: Session = Depends(get_db),
) -> dict:
    host.hostname = _clip(payload.host.hostname, 255) or host.hostname
    host.fqdn = _clip(payload.host.fqdn, 255)
    host.os_family = _clip(payload.host.os_family, 32) or "unknown"
    host.os_version = _clip(payload.host.os_version, 64)
    host.kernel = _clip(payload.host.kernel, 128)
    host.arch = _clip(payload.host.arch, 32)
    host.agent_version = _clip(payload.host.agent_version, 32)
    host.reboot_required = payload.host.reboot_required
    host.last_seen_at = utcnow()

    labels = dict(host.labels or {})
    health = (payload.host.pkg_health or "").strip()
    if health:
        labels["pkg_health"] = health[:200]
    else:
        labels.pop("pkg_health", None)
    # A pending refresh request is satisfied by this report. Record it, because
    # otherwise "I clicked Refresh" and "the agent never reported" look identical
    # in the trail — the flag simply vanishes.
    requested_at = labels.pop("refresh", None)
    host.labels = labels
    if requested_at:
        try:
            stamp = dt.datetime.fromisoformat(requested_at)
            waited = round((utcnow() - stamp).total_seconds(), 1)
        except (TypeError, ValueError):
            waited = None
        audit.record(
            db, action="host.inventory_refreshed", object_type="host", object_id=host.id,
            entity_label=host.hostname,
            after={"requested_at": requested_at, "seconds_waiting": waited,
                   "packages": len(payload.packages)},
        )

    # Upsert the package catalogue, then the per-host rows. Full replacement of
    # this host's rows keeps the inventory honest when packages are removed.
    by_name: dict[tuple[str, str], Package] = {}
    for p in payload.packages:
        key = (p.name, p.arch or "")
        pkg = db.execute(
            select(Package).where(
                Package.ecosystem == host.os_family,
                Package.name == p.name,
                Package.arch == (p.arch or ""),
            )
        ).scalar_one_or_none()
        if pkg is None:
            pkg = Package(ecosystem=host.os_family, name=p.name, arch=p.arch or "")
            db.add(pkg)
            db.flush()
        by_name[key] = pkg

    db.execute(delete(HostPackage).where(HostPackage.host_id == host.id))
    now = utcnow()
    for p in payload.packages:
        pkg = by_name[(p.name, p.arch or "")]
        available = p.available if (p.available and p.available != p.installed) else None
        db.add(
            HostPackage(
                host_id=host.id,
                package_id=pkg.id,
                installed_version=p.installed,
                available_version=available,
                repo_id=None,                      # reserved for a real repository FK
                repo_origin=_clip(p.repo, 160),
                is_security=bool(p.is_security and available),
                first_seen=now,
                last_seen=now,
            )
        )
    try:
        db.commit()
    except SQLAlchemyError as exc:              # pragma: no cover - schema guard
        db.rollback()
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            f"report rejected by the database: {type(exc).__name__}. "
            "That is a schema limit or constraint, not a credential problem — "
            "the server log has the column and value.",
        ) from exc
    return {"ok": True, "packages": len(payload.packages), "server_time": now.isoformat()}
