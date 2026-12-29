"""Patch planning.

The plan is the contract between approval and execution. It is materialised once,
frozen at approval time, and validated against the pinned repository snapshot, so
a patch job can never silently install something different from what was approved.
"""
from __future__ import annotations

import datetime as dt
import json
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Iterable, Sequence

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import settings
from ..models import (
    Host,
    HostPackage,
    HostRepoBinding,
    PatchJob,
    PatchPolicy,
    Snapshot,
    utcnow,
)
from ..versioning import is_newer
from .. import audit


def is_on_hold(host: Host, now: dt.datetime | None = None) -> bool:
    """True while a host is frozen for patching.

    `hold_until` is honoured so an operator can freeze a host until a date and
    have patching resume by itself: a hold nobody remembers to clear is worse
    than no hold at all. A malformed date stays held rather than silently
    releasing a host somebody deliberately froze.
    """
    labels = host.labels or {}
    if str(labels.get("hold", "")).strip().lower() not in {"1", "true", "yes", "on"}:
        return False
    until = str(labels.get("hold_until") or "").strip()
    if not until:
        return True
    try:
        return (now or utcnow()).date() <= dt.date.fromisoformat(until)
    except ValueError:
        return True


@dataclass(slots=True)
class PlanItem:
    name: str
    from_version: str
    to_version: str
    is_security: bool
    repo_id: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def manifest_path(snapshot_id: str) -> Path:
    return Path(settings.repo_root) / "manifests" / f"{snapshot_id}.json"


def load_manifest_index(snapshot_id: str) -> set[tuple[str, str]] | None:
    """Return {(name, version), …} for a snapshot, or None when the manifest is absent."""
    path = manifest_path(snapshot_id)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return {(p["name"], p["version"]) for p in data.get("packages", []) if "name" in p}


def pinned_snapshot(db: Session, host: Host) -> str | None:
    """The snapshot a host's repositories resolve to (lowest priority number wins)."""
    row = db.execute(
        select(HostRepoBinding)
        .where(HostRepoBinding.host_id == host.id)
        .order_by(HostRepoBinding.priority.asc())
    ).scalars().first()
    return row.snapshot_id if row else None


def build_plan(
    db: Session,
    host: Host,
    *,
    snapshot_id: str | None = None,
    security_only: bool = True,
    manifest_index: set[tuple[str, str]] | None | str = "auto",
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return (plan, blocked).

    blocked entries carry a machine-readable `reason`: `manifest_missing`,
    `not_in_snapshot`. Anything blocked is never executed.
    """
    if manifest_index == "auto":
        manifest_index = load_manifest_index(snapshot_id) if snapshot_id else None

    rows: Sequence[HostPackage] = db.execute(
        select(HostPackage).where(HostPackage.host_id == host.id)
    ).scalars().all()

    plan: list[dict[str, Any]] = []
    blocked: list[dict[str, Any]] = []

    for hp in rows:
        available = hp.available_version
        if not available:
            continue
        if not is_newer(available, hp.installed_version, host.os_family):
            continue
        if security_only and not hp.is_security:
            continue

        item = PlanItem(
            name=hp.package.name,
            from_version=hp.installed_version,
            to_version=available,
            is_security=hp.is_security,
            repo_id=hp.repo_id,
        )
        if snapshot_id:
            if manifest_index is None:
                blocked.append({**item.as_dict(), "reason": "manifest_missing"})
                continue
            if (item.name, item.to_version) not in manifest_index:
                blocked.append({**item.as_dict(), "reason": "not_in_snapshot"})
                continue
        plan.append(item.as_dict())

    plan.sort(key=lambda p: (-int(bool(p["is_security"])), p["name"]))
    return plan, blocked


def create_jobs(
    db: Session,
    *,
    policy: PatchPolicy,
    hosts: Iterable[Host],
    actor_id: str | None,
    actor_ip: str = "",
    request_id: str = "",
) -> list[PatchJob]:
    """Materialise one job per host for a policy run."""
    jobs: list[PatchJob] = []
    for host in hosts:
        if is_on_hold(host):
            continue          # frozen by an operator: planning skips it entirely
        snap = pinned_snapshot(db, host)
        plan, blocked = build_plan(db, host, snapshot_id=snap, security_only=policy.security_only)
        if not plan:
            continue
        auto = not policy.require_approval
        job = PatchJob(
            policy_id=policy.id,
            host_id=host.id,
            snapshot_id=snap,
            state="approved" if auto else "pending_approval",
            plan=plan,
            blocked=blocked,
            requested_by=actor_id,
            approved_by=actor_id if auto else None,
            approved_at=utcnow() if auto else None,
        )
        db.add(job)
        db.flush()
        audit.record(
            db,
            action="patch.job.created",
            object_type="patch_job",
            object_id=job.id,
            actor_id=actor_id,
            actor_ip=actor_ip,
            after={
                "host": host.hostname,
                "snapshot_id": snap,
                "packages": len(plan),
                "blocked": len(blocked),
                "auto_approved": auto,
            },
            request_id=request_id,
        )
        jobs.append(job)
    return jobs


def approve(
    db: Session,
    *,
    job: PatchJob,
    approver_id: str,
    group_is_production: bool,
    actor_ip: str = "",
    request_id: str = "",
) -> PatchJob:
    """Approve a job, enforcing the two-person rule on production groups."""
    if job.state != "pending_approval":
        raise ValueError(f"job is {job.state}, not pending_approval")
    if group_is_production and settings.two_person_rule and job.requested_by == approver_id:
        raise PermissionError("two-person rule: the requester cannot approve their own production job")
    job.state = "approved"
    job.approved_by = approver_id
    job.approved_at = utcnow()
    audit.record(
        db,
        action="patch.job.approved",
        object_type="patch_job",
        object_id=job.id,
        actor_id=approver_id,
        actor_ip=actor_ip,
        after={"packages": len(job.plan or []), "snapshot_id": job.snapshot_id},
        request_id=request_id,
    )
    return job


def verify_against_snapshot(db: Session, job: PatchJob) -> dict[str, Any]:
    """Post-approval guard: still true that every planned version exists in the snapshot?"""
    if not job.snapshot_id:
        return {"ok": True, "pinned": False, "mismatches": []}
    snap = db.get(Snapshot, job.snapshot_id)
    if snap is None:
        return {"ok": False, "pinned": True, "mismatches": [{"reason": "snapshot_missing"}]}
    index = load_manifest_index(job.snapshot_id)
    if index is None:
        return {"ok": False, "pinned": True, "mismatches": [{"reason": "manifest_missing"}]}
    mismatches = [
        {"name": p["name"], "version": p["to_version"]}
        for p in (job.plan or [])
        if (p["name"], p["to_version"]) not in index
    ]
    return {"ok": not mismatches, "pinned": True, "mismatches": mismatches}
