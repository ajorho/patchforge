"""Dashboard aggregates, audit access and health."""
from __future__ import annotations

import datetime as dt

from fastapi import APIRouter, Depends
from sqlalchemy import Integer, String, cast, func, or_, select
from sqlalchemy.orm import Session

from .. import audit
from ..config import settings
from ..db import get_db
from ..models import (
    AuditLog,
    Host,
    HostPackage,
    Package,
    PatchJob,
    Repository,
    Snapshot,
    SyncRun,
)
from ..security import Principal, require

router = APIRouter(prefix="/api/v1", tags=["insights"])


@router.get("/dashboard/summary")
def summary(
    _: Principal = Depends(require("host:read")), db: Session = Depends(get_db)
) -> dict:
    now = dt.datetime.now(dt.timezone.utc)
    week_ago = now - dt.timedelta(days=7)

    hosts_total = db.scalar(select(func.count(Host.id))) or 0
    stale = db.scalar(
        select(func.count(Host.id)).where(
            (Host.last_seen_at.is_(None)) | (Host.last_seen_at < now - dt.timedelta(hours=2))
        )
    ) or 0
    reboot = db.scalar(select(func.count(Host.id)).where(Host.reboot_required.is_(True))) or 0

    needing = db.scalar(
        select(func.count(func.distinct(HostPackage.host_id))).where(
            HostPackage.available_version.is_not(None)
        )
    ) or 0
    sec_updates = db.scalar(
        select(func.count(HostPackage.package_id)).where(
            HostPackage.is_security.is_(True), HostPackage.available_version.is_not(None)
        )
    ) or 0

    pending = db.scalar(select(func.count(PatchJob.id)).where(PatchJob.state == "pending_approval")) or 0
    running = db.scalar(select(func.count(PatchJob.id)).where(PatchJob.state == "running")) or 0
    ok7 = db.scalar(
        select(func.count(PatchJob.id)).where(PatchJob.state == "succeeded", PatchJob.finished_at >= week_ago)
    ) or 0
    bad7 = db.scalar(
        select(func.count(PatchJob.id)).where(PatchJob.state == "failed", PatchJob.finished_at >= week_ago)
    ) or 0
    total7 = ok7 + bad7
    compliance = round((ok7 / total7) * 100, 1) if total7 else (100.0 if hosts_total else 0.0)

    repos = db.scalar(select(func.count(Repository.id))) or 0
    snaps = db.scalar(select(func.count(Snapshot.id)).where(Snapshot.state == "live")) or 0
    repo_bytes = db.scalar(select(func.coalesce(func.sum(Repository.size_bytes), 0))) or 0
    failed_syncs = db.scalar(
        select(func.count(SyncRun.id)).where(SyncRun.state == "failed", SyncRun.started_at >= week_ago)
    ) or 0
    last_sync = db.scalar(select(func.max(Repository.last_sync_at)))

    top = db.execute(
        select(
            Package.name,
            func.count(HostPackage.host_id).label("hosts"),
            func.sum(cast(HostPackage.is_security, Integer)).label("security"),
        )
        .join(HostPackage, HostPackage.package_id == Package.id)
        .where(HostPackage.available_version.is_not(None))
        .group_by(Package.name)
        .order_by(func.count(HostPackage.host_id).desc())
        .limit(8)
    ).all()

    recent = db.execute(select(PatchJob).order_by(PatchJob.created_at.desc()).limit(6)).scalars().all()

    return {
        "fleet": {
            "hosts": hosts_total,
            "needing_updates": needing,
            "security_updates": sec_updates,
            "reboot_pending": reboot,
            "stale": stale,
        },
        "patching": {
            "pending_approval": pending,
            "running": running,
            "succeeded_7d": ok7,
            "failed_7d": bad7,
            "compliance_pct": compliance,
        },
        "repos": {
            "count": repos,
            "live_snapshots": snaps,
            "bytes": int(repo_bytes),
            "failed_syncs_7d": failed_syncs,
            "last_sync_at": last_sync.isoformat() if last_sync else None,
        },
        "top_packages": [
            {"name": r[0], "hosts": int(r[1] or 0), "security": int(r[2] or 0)} for r in top
        ],
        "recent_jobs": [
            {
                "id": j.id,
                "host": j.host.hostname if j.host else j.host_id,
                "state": j.state,
                "packages": len(j.plan or []),
                "created_at": j.created_at.isoformat() if j.created_at else None,
            }
            for j in recent
        ],
        "generated_at": now.isoformat(),
    }


@router.get("/audit")
def list_audit(
    _: Principal = Depends(require("audit:read")),
    db: Session = Depends(get_db),
    limit: int = 100,
    offset: int = 0,
    action: str | None = None,
    severity: str | None = None,
    actor: str | None = None,
    q: str | None = None,
    since_id: int | None = None,
) -> dict:
    """Filtered audit search.

    `q` matches the summary, action and entity, which is how an operator actually
    looks for something ("who rolled back", "which repo was purged") rather than
    knowing the exact action identifier in advance.
    """
    stmt = select(AuditLog)
    if action:
        stmt = stmt.where(AuditLog.action.like(f"{action}%") if "%" not in action
                          else AuditLog.action.like(action))
    if severity:
        stmt = stmt.where(AuditLog.severity == severity)
    if actor:
        needle = f"%{actor}%"
        stmt = stmt.where(
            or_(AuditLog.actor_email.like(needle), AuditLog.actor_id.like(needle))
        )
    if q:
        needle = f"%{q}%"
        stmt = stmt.where(or_(
            AuditLog.summary.like(needle), AuditLog.action.like(needle),
            AuditLog.entity_label.like(needle), AuditLog.path.like(needle),
            # payloads hold names the entry itself may not carry (a policy rename,
            # a job's host, a repo slug) — searching them is what makes q useful
            cast(AuditLog.before, String).like(needle),
            cast(AuditLog.after, String).like(needle),
        ))
    if since_id is not None:
        stmt = stmt.where(AuditLog.id > since_id)

    total = db.execute(select(func.count()).select_from(stmt.subquery())).scalar() or 0
    rows = db.execute(
        stmt.order_by(AuditLog.id.desc()).offset(max(0, offset)).limit(min(max(limit, 1), 1000))
    ).scalars().all()

    entries = [
        {
            "id": r.id,
            "ts": r.ts,
            "actor": r.actor_id or "",
            "actor_email": r.actor_email or "",
            "actor_role": r.actor_role or "",
            "action": r.action,
            "severity": r.severity or "info",
            "summary": r.summary or "",
            "entity": r.entity_label or (f"{r.object_type}:{r.object_id}".strip(":")),
            "object": f"{r.object_type}:{r.object_id}".strip(":"),
            "method": r.method or "",
            "path": r.path or "",
            "ip": r.actor_ip or "",
            "request_id": r.request_id or "",
            "before": r.before,
            "after": r.after,
            "entry_hash": r.entry_hash,
            "prev_hash": r.prev_hash,
        }
        for r in rows
    ]
    return {"total": total, "count": len(entries), "offset": offset, "entries": entries}


@router.get("/audit/verify")
def verify_audit(
    _: Principal = Depends(require("audit:read")), db: Session = Depends(get_db)
) -> dict:
    return audit.verify_chain(db)


@router.get("/healthz", include_in_schema=False)
def healthz() -> dict:
    from ..version import API_VERSION

    return {"status": "ok", "env": settings.env, "version": API_VERSION}
