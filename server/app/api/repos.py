"""Repository management: mirrors, snapshots, verification, retention, bootstrap."""
from __future__ import annotations

import re
from typing import Any

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import Session

from .. import audit
from ..config import settings
from ..db import SessionLocal, get_db
from ..models import (
    Host,
    HostRepoBinding,
    PatchJob,
    Repository,
    Snapshot,
    SyncRun,
)
from ..security import Principal, require
from ..services import mirror
from . import repoedge

router = APIRouter(prefix="/api/v1", tags=["repositories"])

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,63}$")


class RepoIn(BaseModel):
    name: str = Field(min_length=2, max_length=128)
    ecosystem: str = Field(pattern="^(deb|rpm|apk)$")
    upstream_url: str = Field(min_length=8, max_length=512)
    dist: str = ""
    components: str = "main"
    archs: str = "amd64"
    gpg_key_fingerprint: str = ""
    trust_mode: str = Field(default="signed", pattern="^(signed|insecure-warn)$")
    mode: str = Field(default="mirror", pattern="^(mirror|proxy-cache)$")
    publish_slug: str = Field(pattern=SLUG_RE.pattern)
    schedule_cron: str = "0 3 * * *"


class BindingIn(BaseModel):
    host_id: str
    repository_id: str
    snapshot_id: str | None = None
    priority: int = 500


class RepoPatch(BaseModel):
    """Fields an operator may change after creation.

    publish_slug and ecosystem are deliberately absent: the slug is the URL every
    host's sources.list already points at, and the ecosystem determines the on-disk
    layout. Changing either silently breaks live hosts — recreate instead.
    """

    name: str | None = Field(default=None, min_length=2, max_length=128)
    upstream_url: str | None = Field(default=None, min_length=8, max_length=512)
    dist: str | None = Field(default=None, max_length=64)
    components: str | None = Field(default=None, max_length=256)
    archs: str | None = Field(default=None, max_length=128)
    mode: str | None = Field(default=None, pattern="^(mirror|proxy-cache)$")
    trust_mode: str | None = Field(default=None, pattern="^(signed|insecure-warn)$")
    gpg_key_fingerprint: str | None = Field(default=None, max_length=128)
    schedule_cron: str | None = Field(default=None, max_length=64)


def _repo_view(repo: Repository) -> dict[str, Any]:
    return {
        "id": repo.id,
        "name": repo.name,
        "ecosystem": repo.ecosystem,
        "upstream_url": repo.upstream_url,
        "dist": repo.dist,
        "components": repo.components,
        "archs": repo.archs,
        "mode": repo.mode,
        "trust_mode": repo.trust_mode,
        "status": repo.status,
        "publish_slug": repo.publish_slug,
        "size_bytes": repo.size_bytes,
        "last_sync_at": repo.last_sync_at.isoformat() if repo.last_sync_at else None,
        "public_url": f"{settings.repo_public_base.rstrip('/')}/{repo.publish_slug}",
    }


def _validate_upstream(url: str) -> None:
    lowered = url.lower()
    if not lowered.startswith(("http://", "https://", "rsync://")):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "upstream must be http(s)/rsync")
    # SSRF guard: refuse link-local / metadata endpoints.
    if any(bad in lowered for bad in ("169.254.169.254", "metadata.google", "127.0.0.1", "[::1]")):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "upstream host is not allowed")


@router.get("/repositories")
def list_repos(
    _: Principal = Depends(require("repo:read")), db: Session = Depends(get_db)
) -> list[dict]:
    repos = db.execute(select(Repository).order_by(Repository.name)).scalars().all()
    views = []
    for r in repos:
        view = _repo_view(r)
        if r.mode == "proxy-cache":
            usage = repoedge.tree_usage(repoedge._cache_root(r.publish_slug))
            usage["max_bytes"] = settings.cache_max_bytes
            usage["pct"] = round(usage["bytes"] / settings.cache_max_bytes * 100, 1) if settings.cache_max_bytes else 0.0
            usage["stats"] = repoedge.stats_snapshot(r.publish_slug)
            view["cache"] = usage
        views.append(view)
    return views


@router.get("/repositories/{repo_id}/cache")
def repo_cache_stats(
    repo_id: str,
    _: Principal = Depends(require("repo:read")),
    db: Session = Depends(get_db),
) -> dict:
    repo = db.get(Repository, repo_id)
    if repo is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "repository not found")
    usage = repoedge.tree_usage(repoedge._cache_root(repo.publish_slug))
    usage.update(
        {
            "publish_slug": repo.publish_slug,
            "mode": repo.mode,
            "max_bytes": settings.cache_max_bytes,
            "pct": round(usage["bytes"] / settings.cache_max_bytes * 100, 1) if settings.cache_max_bytes else 0.0,
            "metadata_ttl_s": settings.cache_metadata_ttl_s,
            "package_ttl_s": settings.cache_package_ttl_s,
            "inactive_days": settings.cache_inactive_days,
        }
    )
    return usage


@router.delete("/repositories/{repo_id}/cache")
def purge_repo_cache(
    repo_id: str,
    principal: Principal = Depends(require("repo:sync")),
    db: Session = Depends(get_db),
) -> dict:
    """Empty the on-demand cache for one repository.

    Safe at any time: every byte is re-fetchable from upstream, and apt clients
    simply see a slow first request afterwards. Audited because it is a
    deliberate capacity action, not routine.
    """
    repo = db.get(Repository, repo_id)
    if repo is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "repository not found")
    result = repoedge.purge_cache(repo.publish_slug)
    audit.record(
        db, action="repository.cache_purged", object_type="repository", object_id=repo.id,
        actor_id=principal.id, actor_ip=principal.ip, after=result,
    )
    db.commit()
    return result


@router.post("/repositories", status_code=status.HTTP_201_CREATED)
def create_repo(
    payload: RepoIn,
    principal: Principal = Depends(require("repo:write")),
    db: Session = Depends(get_db),
) -> dict:
    _validate_upstream(payload.upstream_url)
    if db.execute(select(Repository).where(Repository.name == payload.name)).scalar_one_or_none():
        raise HTTPException(status.HTTP_409_CONFLICT, "repository name already exists")
    if db.execute(
        select(Repository).where(Repository.publish_slug == payload.publish_slug)
    ).scalar_one_or_none():
        raise HTTPException(status.HTTP_409_CONFLICT, "publish_slug already in use")
    repo = Repository(**payload.model_dump())
    db.add(repo)
    db.flush()
    audit.record(
        db, action="repo.created", object_type="repository", object_id=repo.id,
        actor_id=principal.id, actor_ip=principal.ip, after=payload.model_dump(),
    )
    db.commit()
    return _repo_view(repo)


@router.patch("/repositories/{repo_id}")
def update_repo(
    repo_id: str,
    payload: RepoPatch,
    principal: Principal = Depends(require("repo:write")),
    db: Session = Depends(get_db),
) -> dict:
    """Change a mirror's definition without losing snapshots or host bindings.

    Existing snapshots keep the content they were built from; the new values take
    effect on the next sync. That is the point of the snapshot model — an edit
    cannot retroactively change bytes a host has already been offered.
    """
    repo = db.get(Repository, repo_id)
    if repo is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "repository not found")

    before: dict[str, Any] = {}
    after: dict[str, Any] = {}
    for field in payload.model_fields_set:
        new = getattr(payload, field)
        if new is None:
            continue
        old = getattr(repo, field)
        if old == new:
            continue
        if field == "upstream_url":
            _validate_upstream(new)
        if field == "name":
            clash = db.execute(
                select(Repository).where(Repository.name == new, Repository.id != repo_id)
            ).scalar_one_or_none()
            if clash is not None:
                raise HTTPException(status.HTTP_409_CONFLICT, "another repository has that name")
        before[field] = old
        after[field] = new
        setattr(repo, field, new)

    if not after:
        return _repo_view(repo)

    audit.record(
        db, action="repository.updated", object_type="repository", object_id=repo.id,
        actor_id=principal.id, actor_ip=principal.ip, before=before, after=after,
    )
    db.commit()
    view = _repo_view(repo)
    view["changed"] = list(after)
    view["note"] = "changes apply on the next sync; existing snapshots are unchanged"
    return view


@router.delete("/repositories/{repo_id}")
def delete_repo(
    repo_id: str,
    force: bool = False,
    principal: Principal = Depends(require("repo:write")),
    db: Session = Depends(get_db),
) -> dict:
    """Remove a repository definition, its snapshots and sync history.

    Published files are left on disk on purpose: deleting them under a host that
    is mid-transaction would cause the kind of half-applied apt state this
    platform exists to avoid. The response names the directory to clean up.
    """
    repo = db.get(Repository, repo_id)
    if repo is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "repository not found")

    bindings = db.scalar(
        select(func.count()).select_from(HostRepoBinding)
        .where(HostRepoBinding.repository_id == repo_id)
    ) or 0
    if bindings and not force:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail={
                "message": f"{bindings} host binding(s) still use this repository",
                "hint": "unbind the hosts first, or repeat with ?force=true",
            },
        )

    snap_ids = [
        row[0] for row in db.execute(
            select(Snapshot.id).where(Snapshot.repository_id == repo_id)
        ).all()
    ]
    if snap_ids:
        # jobs pinned to these snapshots must not dangle
        db.execute(
            update(PatchJob).where(PatchJob.snapshot_id.in_(snap_ids)).values(snapshot_id=None)
        )

    name, slug, eco, mode = repo.name, repo.publish_slug, repo.ecosystem, repo.mode
    db.execute(delete(HostRepoBinding).where(HostRepoBinding.repository_id == repo_id))
    db.execute(delete(SyncRun).where(SyncRun.repository_id == repo_id))
    db.execute(delete(Snapshot).where(Snapshot.repository_id == repo_id))
    db.delete(repo)

    audit.record(
        db, action="repository.deleted", object_type="repository", object_id=repo_id,
        actor_id=principal.id, actor_ip=principal.ip,
        before={"name": name, "slug": slug, "ecosystem": eco, "mode": mode,
                "bindings_removed": bindings, "snapshots_removed": len(snap_ids)},
    )
    db.commit()
    return {
        "deleted": repo_id,
        "name": name,
        "bindings_removed": bindings,
        "snapshots_removed": len(snap_ids),
        "note": f"published files remain under data/repo/{slug}",
    }


def _sync_worker(repo_id: str, actor_id: str | None, request_id: str) -> None:
    """Background entry point: owns its own session so the request session can close."""
    db = SessionLocal()
    try:
        repo = db.get(Repository, repo_id)
        if repo is None:
            return
        mirror.sync_repository(db, repo, actor_id=actor_id, request_id=request_id)
    finally:
        db.close()


@router.post("/repositories/{repo_id}/sync", status_code=status.HTTP_202_ACCEPTED)
def sync_repo(
    repo_id: str,
    background: BackgroundTasks,
    principal: Principal = Depends(require("repo:sync")),
    db: Session = Depends(get_db),
) -> dict:
    repo = db.get(Repository, repo_id)
    if repo is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "repository not found")
    running = db.execute(
        select(SyncRun).where(SyncRun.repository_id == repo.id, SyncRun.state == "running")
    ).scalars().first()
    if running:
        raise HTTPException(status.HTTP_409_CONFLICT, "a sync is already running for this repository")
    background.add_task(_sync_worker, repo.id, principal.id, "")
    return {"accepted": True, "repository": repo.name}


@router.get("/repositories/{repo_id}/snapshots")
def list_snapshots(
    repo_id: str,
    _: Principal = Depends(require("repo:read")),
    db: Session = Depends(get_db),
) -> list[dict]:
    snaps = db.execute(
        select(Snapshot).where(Snapshot.repository_id == repo_id).order_by(Snapshot.seq.desc())
    ).scalars().all()
    return [
        {
            "id": s.id, "seq": s.seq, "state": s.state,
            "created_at": s.created_at.isoformat() if s.created_at else None,
            "packages": s.package_count, "size_bytes": s.size_bytes,
            "manifest_sha256": s.manifest_sha256,
            "retention_until": s.retention_until.isoformat() if s.retention_until else None,
        }
        for s in snaps
    ]


@router.get("/repositories/{repo_id}/runs")
def list_runs(
    repo_id: str,
    _: Principal = Depends(require("repo:read")),
    db: Session = Depends(get_db),
    limit: int = 25,
) -> list[dict]:
    runs = db.execute(
        select(SyncRun).where(SyncRun.repository_id == repo_id)
        .order_by(SyncRun.started_at.desc()).limit(min(limit, 100))
    ).scalars().all()
    return [
        {
            "id": r.id, "state": r.state, "stage": r.stage,
            "started_at": r.started_at.isoformat() if r.started_at else None,
            "finished_at": r.finished_at.isoformat() if r.finished_at else None,
            "bytes_in": r.bytes_in, "error": r.error, "log": r.log[-8000:],
        }
        for r in runs
    ]


@router.post("/snapshots/{snapshot_id}/verify")
def verify_snapshot(
    snapshot_id: str,
    _: Principal = Depends(require("repo:read")),
    db: Session = Depends(get_db),
) -> dict:
    snap = db.get(Snapshot, snapshot_id)
    if snap is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "snapshot not found")
    result = mirror.verify_snapshot(snap)
    audit.record(
        db, action="repo.snapshot.verified", object_type="snapshot", object_id=snap.id,
        after={"ok": result["ok"], "checked": result.get("index_files", 0)},
    )
    db.commit()
    return result


@router.post("/repositories/{repo_id}/retention")
def run_retention(
    repo_id: str,
    principal: Principal = Depends(require("repo:approve")),
    db: Session = Depends(get_db),
) -> dict:
    repo = db.get(Repository, repo_id)
    if repo is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "repository not found")
    retired = mirror.apply_retention(db, repo)
    audit.record(
        db, action="repo.retention.applied", object_type="repository", object_id=repo.id,
        actor_id=principal.id, actor_ip=principal.ip, after={"retired": retired},
    )
    db.commit()
    return {"retired": retired, "count": len(retired)}


@router.post("/bindings", status_code=status.HTTP_201_CREATED)
def bind_host(
    payload: BindingIn,
    principal: Principal = Depends(require("repo:write")),
    db: Session = Depends(get_db),
) -> dict:
    host = db.get(Host, payload.host_id)
    repo = db.get(Repository, payload.repository_id)
    if host is None or repo is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "host or repository not found")
    if payload.snapshot_id and db.get(Snapshot, payload.snapshot_id) is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "unknown snapshot_id")

    existing = db.get(HostRepoBinding, (payload.host_id, payload.repository_id))
    if existing is None:
        existing = HostRepoBinding(host_id=payload.host_id, repository_id=payload.repository_id)
        db.add(existing)
    existing.snapshot_id = payload.snapshot_id
    existing.priority = payload.priority
    audit.record(
        db, action="host.repo.bound", object_type="host", object_id=host.id,
        actor_id=principal.id, actor_ip=principal.ip,
        after={"repository": repo.name, "snapshot_id": payload.snapshot_id, "priority": payload.priority},
    )
    db.commit()
    return {"ok": True, "host": host.hostname, "repository": repo.name}


@router.get("/repositories/{repo_id}/bootstrap")
def bootstrap_snippet(
    repo_id: str,
    _: Principal = Depends(require("repo:read")),
    db: Session = Depends(get_db),
) -> dict:
    """Config a host needs to consume this repository instead of upstream."""
    repo = db.get(Repository, repo_id)
    if repo is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "repository not found")
    url = f"{settings.repo_public_base.rstrip('/')}/{repo.publish_slug}"
    if repo.ecosystem == "deb":
        snippet = (
            "deb [signed-by=/etc/apt/keyrings/patchforge.gpg] "
            f"{url} {repo.dist} {repo.components}"
        )
        path = "/etc/apt/sources.list.d/patchforge.list"
    elif repo.ecosystem == "rpm":
        snippet = "\n".join([
            f"[{repo.publish_slug}]",
            f"name={repo.name} (PatchForge mirror)",
            f"baseurl={url}",
            "enabled=1",
            "gpgcheck=1",
            f"gpgkey={url}/RPM-GPG-KEY-{repo.publish_slug}",
        ])
        path = f"/etc/yum.repos.d/patchforge-{repo.publish_slug}.repo"
    else:
        snippet = f"{url}/${{release}}/main"
        path = "/etc/apk/repositories"
    return {"path": path, "content": snippet, "public_url": url}
