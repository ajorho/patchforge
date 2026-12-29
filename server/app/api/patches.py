"""Patch policies, jobs, approvals, rollback and agent job dispatch."""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import audit
from ..db import get_db
from ..models import (
    Host,
    HostGroup,
    PatchJob,
    PatchPolicy,
    Snapshot,
    utcnow,
)
from ..security import Principal, get_current_host, require
from ..services import planner, scheduler

router = APIRouter(prefix="/api/v1", tags=["patching"])


class PolicyIn(BaseModel):
    name: str = Field(min_length=2, max_length=128)
    group_id: str | None = None
    cron: str = "0 2 * * 6"
    security_only: bool = True
    require_approval: bool = True
    ring_strategy: str = "canary,wave1,wave2,fleet"
    max_concurrency: int = Field(default=10, ge=1, le=500)
    failure_threshold_pct: int = Field(default=10, ge=0, le=100)
    reboot_policy: str = Field(default="never", pattern="^(never|if-required|always)$")
    window_start: str = "02:00"
    window_end: str = "05:00"
    enabled: bool = True


class RunIn(BaseModel):
    policy_id: str
    host_ids: list[str] = Field(min_length=1, max_length=2000)


class AgentJobsOut(BaseModel):
    """What an agent receives on every poll."""

    jobs: list[dict]
    refresh: bool = False


class ResultIn(BaseModel):
    exit_code: int
    log: str = ""
    failure_reason: str = ""
    reboot_required: bool = False


class LogChunkIn(BaseModel):
    chunk: str = Field(max_length=20_000)


def _job_view(job: PatchJob, policy_name: str | None = None,
              group: tuple[bool, str] | None = None) -> dict[str, Any]:
    is_prod, group_name = (group or (False, ""))
    return {
        "id": job.id,
        "host": job.host.hostname if job.host else job.host_id,
        "host_id": job.host_id,
        "group": group_name,
        "group_is_production": is_prod,
        "policy": policy_name or "",
        "state": job.state,
        "snapshot_id": job.snapshot_id,
        "packages": len(job.plan or []),
        "blocked": len(job.blocked or []),
        "plan": job.plan or [],
        "blocked_items": job.blocked or [],
        "requested_by": job.requested_by,
        "approved_by": job.approved_by,
        "approved_at": job.approved_at.isoformat() if job.approved_at else None,
        "started_at": job.started_at.isoformat() if job.started_at else None,
        "finished_at": job.finished_at.isoformat() if job.finished_at else None,
        "exit_code": job.exit_code,
        "failure_reason": job.failure_reason,
        "created_at": job.created_at.isoformat() if job.created_at else None,
    }


@router.get("/policies")
def list_policies(
    _: Principal = Depends(require("patch:read")), db: Session = Depends(get_db)
) -> list[dict]:
    rows = db.execute(select(PatchPolicy).order_by(PatchPolicy.name)).scalars().all()
    return [
        {
            "id": p.id, "name": p.name, "group_id": p.group_id, "cron": p.cron,
            "security_only": p.security_only, "require_approval": p.require_approval,
            "ring_strategy": p.ring_strategy, "max_concurrency": p.max_concurrency,
            "failure_threshold_pct": p.failure_threshold_pct, "reboot_policy": p.reboot_policy,
            "window": f"{p.window_start}-{p.window_end}", "enabled": p.enabled,
            "next_fire": scheduler.next_fire(p.cron) if p.enabled else None,
        }
        for p in rows
    ]


@router.get("/scheduler")
def scheduler_state(_: Principal = Depends(require("patch:read"))) -> dict:
    """Is the scheduler alive, and when did each policy/repo last fire."""
    return scheduler.status()


@router.post("/policies/{policy_id}/run", status_code=status.HTTP_201_CREATED)
def run_policy_now(
    policy_id: str,
    principal: Principal = Depends(require("patch:request")),
    db: Session = Depends(get_db),
) -> dict:
    """Fire a policy immediately, exactly as its cron would.

    Exists so an operator can prove a schedule works without waiting for 2 AM —
    and so the scheduler's code path has a manual trigger to test against.
    Approval is still honoured: jobs land in the queue when require_approval.
    """
    policy = db.get(PatchPolicy, policy_id)
    if policy is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "policy not found")
    hosts = list(db.execute(_policy_hosts_stmt(policy)).scalars().all())
    if not hosts:
        raise HTTPException(status.HTTP_409_CONFLICT, "policy matches no hosts")
    held = [h.hostname for h in hosts if planner.is_on_hold(h)]
    jobs = planner.create_jobs(
        db, policy=policy, hosts=hosts, actor_id=principal.id, actor_ip=principal.ip
    )
    if not jobs and held:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            {
                "message": "every host in scope is on hold: " + ", ".join(sorted(held)[:5]),
                "hint": "Release the hold from the host drawer to let this schedule patch them.",
            },
        )
    audit.record(
        db, action="policy.manual_run", object_type="patch_policy", object_id=policy.id,
        actor_id=principal.id, actor_ip=principal.ip,
        after={"jobs": len(jobs), "hosts": len(hosts)}, entity_label=policy.name,
    )
    db.commit()
    return {"created": len(jobs), "jobs": [_job_view(j) for j in jobs]}


def _policy_hosts_stmt(policy: PatchPolicy):
    stmt = select(Host)
    if policy.group_id:
        stmt = stmt.where(Host.group_id == policy.group_id)
    return stmt


class PolicyPatchIn(BaseModel):
    """Every field optional: PATCH sends only what changed."""

    name: str | None = Field(default=None, min_length=2, max_length=128)
    group_id: str | None = None
    cron: str | None = None
    security_only: bool | None = None
    require_approval: bool | None = None
    enabled: bool | None = None
    reboot_policy: str | None = Field(default=None, pattern="^(never|if-required|always)$")
    window_start: str | None = Field(default=None, pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    window_end: str | None = Field(default=None, pattern=r"^([01]\d|2[0-3]):[0-5]\d$")


@router.patch("/policies/{policy_id}")
def update_policy(
    policy_id: str,
    payload: PolicyPatchIn,
    principal: Principal = Depends(require("patch:request")),
    db: Session = Depends(get_db),
) -> dict:
    policy = db.get(PatchPolicy, policy_id)
    if policy is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "policy not found")

    changes = payload.model_dump(exclude_unset=True)
    if "cron" in changes and changes["cron"] is not None:
        if scheduler.next_fire(changes["cron"]) is None:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                f"cron expression {changes['cron']!r} is not valid — use five fields, e.g. '0 2 * * 6'",
            )
    if changes.get("group_id") and db.get(HostGroup, changes["group_id"]) is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "unknown group_id")
    if "name" in changes and changes["name"] and changes["name"] != policy.name:
        clash = db.execute(
            select(PatchPolicy).where(PatchPolicy.name == changes["name"])
        ).scalar_one_or_none()
        if clash is not None:
            raise HTTPException(status.HTTP_409_CONFLICT, "policy name already exists")

    before = {k: getattr(policy, k) for k in changes}
    for field, value in changes.items():
        setattr(policy, field, value)
    audit.record(
        db, action="policy.updated", object_type="patch_policy", object_id=policy.id,
        actor_id=principal.id, actor_ip=principal.ip,
        before=before, after=changes, entity_label=policy.name,
    )
    db.commit()
    return {
        "id": policy.id, "name": policy.name, "cron": policy.cron, "enabled": policy.enabled,
        "window": f"{policy.window_start}-{policy.window_end}",
        "next_fire": scheduler.next_fire(policy.cron) if policy.enabled else None,
    }


@router.delete("/policies/{policy_id}")
def delete_policy(
    policy_id: str,
    principal: Principal = Depends(require("patch:request")),
    db: Session = Depends(get_db),
) -> dict:
    """Refuses while jobs reference the policy — the audit trail outlives the schedule."""
    policy = db.get(PatchPolicy, policy_id)
    if policy is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "policy not found")
    used = db.execute(
        select(PatchJob.id).where(PatchJob.policy_id == policy_id).limit(1)
    ).first()
    if used is not None:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            {
                "message": f"'{policy.name}' has job history and cannot be deleted",
                "hint": "Disable it instead — a disabled policy keeps its history and never fires.",
            },
        )
    name = policy.name
    db.delete(policy)
    audit.record(
        db, action="policy.deleted", object_type="patch_policy", object_id=policy_id,
        actor_id=principal.id, actor_ip=principal.ip, before={"name": name},
        entity_label=name,
    )
    db.commit()
    return {"deleted": policy_id, "name": name}


@router.post("/policies", status_code=status.HTTP_201_CREATED)
def create_policy(
    payload: PolicyIn,
    principal: Principal = Depends(require("patch:request")),
    db: Session = Depends(get_db),
) -> dict:
    if payload.group_id and db.get(HostGroup, payload.group_id) is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "unknown group_id")
    if scheduler.next_fire(payload.cron) is None:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            f"cron expression {payload.cron!r} is not valid — use five fields, e.g. '0 2 * * 6'",
        )
    if db.execute(select(PatchPolicy).where(PatchPolicy.name == payload.name)).scalar_one_or_none():
        raise HTTPException(status.HTTP_409_CONFLICT, "policy name already exists")
    policy = PatchPolicy(**payload.model_dump())
    db.add(policy)
    db.flush()
    audit.record(
        db, action="policy.created", object_type="patch_policy", object_id=policy.id,
        actor_id=principal.id, actor_ip=principal.ip, after=payload.model_dump(),
        entity_label=policy.name,
    )
    db.commit()
    return {"id": policy.id, "name": policy.name}


@router.post("/patch-runs", status_code=status.HTTP_201_CREATED)
def create_run(
    payload: RunIn,
    principal: Principal = Depends(require("patch:request")),
    db: Session = Depends(get_db),
) -> dict:
    policy = db.get(PatchPolicy, payload.policy_id)
    if policy is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "policy not found")
    if not policy.enabled:
        raise HTTPException(status.HTTP_409_CONFLICT, "policy is disabled")

    hosts = db.execute(select(Host).where(Host.id.in_(payload.host_ids))).scalars().all()
    if len(hosts) != len(set(payload.host_ids)):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "one or more host ids are unknown")

    held = [h.hostname for h in hosts if planner.is_on_hold(h)]
    jobs = planner.create_jobs(
        db, policy=policy, hosts=hosts, actor_id=principal.id, actor_ip=principal.ip
    )
    db.commit()
    hint = ""
    if held and not jobs:
        hint = "every host in scope is on hold: " + ", ".join(sorted(held)[:5])
    elif held:
        hint = "skipped (on hold): " + ", ".join(sorted(held)[:5])
    return {
        "jobs": [_job_view(j) for j in jobs],
        "created": len(jobs),
        "held": held,
        "hint": hint,
    }


def _policy_names(db: Session, jobs: list[PatchJob]) -> dict[str, str]:
    ids = {j.policy_id for j in jobs if j.policy_id}
    if not ids:
        return {}
    rows = db.execute(select(PatchPolicy.id, PatchPolicy.name).where(PatchPolicy.id.in_(ids))).all()
    return {row[0]: row[1] for row in rows}


def _job_groups(db: Session, jobs: list[PatchJob]) -> dict[str, tuple[bool, str]]:
    """host_id -> (group is_production, group name) for the hosts in this batch."""
    host_ids = {j.host_id for j in jobs}
    if not host_ids:
        return {}
    rows = db.execute(
        select(Host.id, HostGroup.is_production, HostGroup.name)
        .outerjoin(HostGroup, Host.group_id == HostGroup.id)
        .where(Host.id.in_(host_ids))
    ).all()
    return {r[0]: (bool(r[1]), r[2] or "") for r in rows}


@router.get("/jobs")
def list_jobs(
    _: Principal = Depends(require("patch:read")),
    db: Session = Depends(get_db),
    state: str | None = None,
    limit: int = 100,
) -> list[dict]:
    stmt = select(PatchJob).order_by(PatchJob.created_at.desc()).limit(min(limit, 500))
    if state:
        stmt = stmt.where(PatchJob.state == state)
    jobs = db.execute(stmt).scalars().all()
    names = _policy_names(db, jobs)
    groups = _job_groups(db, jobs)
    return [
        _job_view(j, names.get(j.policy_id), groups.get(j.host_id))
        for j in jobs
    ]


@router.get("/jobs/{job_id}")
def get_job(
    job_id: str,
    _: Principal = Depends(require("patch:read")),
    db: Session = Depends(get_db),
) -> dict:
    job = db.get(PatchJob, job_id)
    if job is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "job not found")
    names = _policy_names(db, [job])
    groups = _job_groups(db, [job])
    return {**_job_view(job, names.get(job.policy_id), groups.get(job.host_id)),
            "log": job.log, "verify": planner.verify_against_snapshot(db, job)}


@router.post("/jobs/{job_id}/approve")
def approve_job(
    job_id: str,
    principal: Principal = Depends(require("patch:approve")),
    db: Session = Depends(get_db),
) -> dict:
    job = db.get(PatchJob, job_id)
    if job is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "job not found")
    host = db.get(Host, job.host_id)
    group = db.get(HostGroup, host.group_id) if host and host.group_id else None
    try:
        planner.approve(
            db, job=job, approver_id=principal.id,
            group_is_production=bool(group and group.is_production),
            actor_ip=principal.ip,
        )
    except PermissionError as exc:
        db.rollback()
        where = group.name if group else "a production group"
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            f"{exc}. Host {host.hostname if host else ''} is in '{where}'. "
            "Sign in with a different approver account (top bar → Users can create one), "
            "or clear the production flag on that group if this is a lab host.",
        ) from exc
    except ValueError as exc:
        db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc

    guard = planner.verify_against_snapshot(db, job)
    if not guard["ok"]:
        db.rollback()
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"snapshot drift: plan no longer satisfiable ({len(guard['mismatches'])} mismatch(es))",
        )
    db.commit()
    return {"ok": True, "job": _job_view(job)}


@router.post("/jobs/{job_id}/cancel")
def cancel_job(
    job_id: str,
    principal: Principal = Depends(require("patch:approve")),
    db: Session = Depends(get_db),
) -> dict:
    job = db.get(PatchJob, job_id)
    if job is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "job not found")
    if job.state in {"succeeded", "failed", "cancelled"}:
        raise HTTPException(status.HTTP_409_CONFLICT, f"job already {job.state}")
    previous, job.state = job.state, "cancelled"
    job.finished_at = utcnow()
    audit.record(
        db, action="patch.job.cancelled", object_type="patch_job", object_id=job.id,
        actor_id=principal.id, actor_ip=principal.ip, before={"state": previous},
        after={"state": job.state},
    )
    db.commit()
    return {"ok": True, "job": _job_view(job)}


@router.post("/jobs/{job_id}/rollback", status_code=status.HTTP_201_CREATED)
def rollback_job(
    job_id: str,
    principal: Principal = Depends(require("patch:request")),
    db: Session = Depends(get_db),
) -> dict:
    """Create a job that reverses this one: every package back to its `from_version`.

    The snapshot is a *bonus*, not a requirement. A job's plan already names both
    versions, so the reversal is fully determined without one; pinning an older
    snapshot only adds the guarantee that the older files are still served. With
    proxy-cache repositories no snapshots exist at all, and refusing here would
    make rollback unreachable for the whole fleet — so an unpinned rollback is
    created and the response says plainly which guarantee the operator is getting.
    """
    job = db.get(PatchJob, job_id)
    if job is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "job not found")
    if not job.plan:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            {"message": "this job has no plan to reverse", "hint": "nothing was planned, so there is nothing to undo."},
        )

    prev = None
    note = ""
    if job.snapshot_id:
        snap = db.get(Snapshot, job.snapshot_id)
        if snap is not None:
            prev = db.execute(
                select(Snapshot)
                .where(Snapshot.repository_id == snap.repository_id, Snapshot.seq < snap.seq,
                       Snapshot.state == "live")
                .order_by(Snapshot.seq.desc())
                .limit(1)
            ).scalar_one_or_none()
            if prev is None:
                note = ("No earlier snapshot exists, so this rollback is not snapshot-pinned: "
                        "it installs the exact versions this run replaced, and fails if the "
                        "repositories no longer offer them.")
    else:
        note = ("This run was not snapshot-pinned, so the rollback installs the exact "
                "versions it replaced from whatever the repositories offer now; it fails "
                "loudly if those builds have been superseded.")

    plan = [
        {
            "name": p["name"],
            "from_version": p["to_version"],
            "to_version": p["from_version"],
            "is_security": p.get("is_security", False),
            "direction": "downgrade",
        }
        for p in job.plan
    ]
    rollback = PatchJob(
        policy_id=job.policy_id, host_id=job.host_id,
        snapshot_id=prev.id if prev else None,
        state="pending_approval", plan=plan, blocked=[],
        requested_by=principal.id,
    )
    db.add(rollback)
    db.flush()
    audit.record(
        db, action="patch.job.rollback_created", object_type="patch_job", object_id=rollback.id,
        actor_id=principal.id, actor_ip=principal.ip,
        after={"of_job": job.id, "snapshot_id": rollback.snapshot_id,
               "snapshot_pinned": prev is not None, "packages": len(plan)},
    )
    db.commit()
    view = _job_view(rollback)
    view["note"] = note
    view["snapshot_pinned"] = prev is not None
    return view


@router.post("/hosts/{host_id}/plan", status_code=status.HTTP_201_CREATED)
def plan_for_host(
    host_id: str,
    security_only: bool = False,
    principal: Principal = Depends(require("patch:request")),
    db: Session = Depends(get_db),
) -> dict:
    """One-click planning for a single host.

    `security_only=true` is the safe default for a first run: it plans the handful
    of security updates instead of every pending package, which keeps the apt
    transaction short and the blast radius small.
    """
    host = db.get(Host, host_id)
    if host is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "host not found")
    if planner.is_on_hold(host):
        labels = host.labels or {}
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            {
                "message": f"{host.hostname} is on hold"
                           + (f": {labels.get('hold_reason')}" if labels.get("hold_reason") else ""),
                "hint": "Release the hold from the host drawer before planning, "
                        "or the rollback you just made will be undone.",
            },
        )
    policy_name = "ad-hoc security" if security_only else "ad-hoc patch"
    policy = db.execute(
        select(PatchPolicy).where(PatchPolicy.name == policy_name)
    ).scalar_one_or_none()
    if policy is None:
        policy = PatchPolicy(
            name=policy_name,
            group_id=None,
            security_only=security_only,
            require_approval=True,
            ring_strategy="fleet",
            max_concurrency=5,
            failure_threshold_pct=10,
            reboot_policy="never",
        )
        db.add(policy)
        db.flush()

    jobs = planner.create_jobs(
        db, policy=policy, hosts=[host], actor_id=principal.id, actor_ip=principal.ip
    )
    db.commit()
    return {
        "created": len(jobs),
        "host": host.hostname,
        "packages": sum(len(j.plan or []) for j in jobs),
        "security_only": security_only,
        "jobs": [_job_view(j, policy.name) for j in jobs],
        "hint": "" if jobs else "the host reported no pending updates",
    }


# ---------------------------------------------------------------------------
# Agent job channel
# ---------------------------------------------------------------------------
@router.get("/agent/jobs")
def agent_jobs(
    request: Request,
    host: Host = Depends(get_current_host),
    db: Session = Depends(get_db),
):
    """Jobs this host may run, plus any pending refresh request.

    Agents older than 0.2.0 expect a bare list here and crash on a dict — they
    report inventory happily and never collect work, which looks like a stalled
    queue. Those get the legacy shape until they are upgraded.
    """
    jobs = db.execute(
        select(PatchJob)
        .where(PatchJob.host_id == host.id, PatchJob.state == "approved")
        .order_by(PatchJob.created_at.asc())
        .limit(5)
    ).scalars().all()
    jobs_out = [
        {
            "id": j.id,
            "snapshot_id": j.snapshot_id,
            "packages": [{"name": p["name"], "to_version": p["to_version"]} for p in (j.plan or [])],
            "direction": (j.plan or [{}])[0].get("direction", "upgrade") if j.plan else "upgrade",
        }
        for j in jobs
    ]
    # set by an operator's "refresh now"; cleared when the agent reports
    refresh = bool((host.labels or {}).get("refresh"))

    ua = (request.headers.get("user-agent") or "").lower()
    if "patchforge-agent/0.1" in ua:
        return JSONResponse(content=jobs_out)
    return AgentJobsOut(jobs=jobs_out, refresh=refresh)


@router.post("/agent/jobs/{job_id}/start")
def agent_job_start(
    job_id: str,
    host: Host = Depends(get_current_host),
    db: Session = Depends(get_db),
) -> dict:
    job = db.get(PatchJob, job_id)
    if job is None or job.host_id != host.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "job not found for this host")
    if job.state != "approved":
        raise HTTPException(status.HTTP_409_CONFLICT, f"job is {job.state}")
    job.state = "running"
    job.started_at = utcnow()
    job.last_activity_at = job.started_at
    audit.record(db, action="patch.job.started", object_type="patch_job", object_id=job.id)
    db.commit()
    return {"ok": True}


@router.post("/agent/jobs/{job_id}/log")
def agent_job_log(
    job_id: str,
    payload: LogChunkIn,
    host: Host = Depends(get_current_host),
    db: Session = Depends(get_db),
) -> dict:
    """Append a streamed chunk of patch output while the job runs.

    The agent flushes every couple of seconds, so an operator can watch the
    transaction instead of waiting for the final result. The completed result
    overwrites this buffer with the full log, so nothing is duplicated.
    """
    job = db.get(PatchJob, job_id)
    if job is None or job.host_id != host.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "job not found for this host")
    if job.state != "running":
        raise HTTPException(status.HTTP_409_CONFLICT, f"job is {job.state}")
    job.log = ((job.log or "") + payload.chunk)[-200_000:]
    job.last_activity_at = utcnow()
    db.commit()
    return {"ok": True, "bytes": len(job.log)}


@router.post("/agent/jobs/{job_id}/result")
def agent_job_result(
    job_id: str,
    payload: ResultIn,
    host: Host = Depends(get_current_host),
    db: Session = Depends(get_db),
) -> dict:
    job = db.get(PatchJob, job_id)
    if job is None or job.host_id != host.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "job not found for this host")
    # A supervised run can be declared failed while the agent is still alive
    # (apt blocked on a lock, a hung prompt). The agent's own result is the
    # truth about what happened, so let it correct the verdict instead of
    # discarding the only real evidence because of a guard.
    if job.state not in ("running", "failed"):
        raise HTTPException(status.HTTP_409_CONFLICT, f"job is {job.state}")
    recovered = job.state == "failed"
    job.state = "succeeded" if payload.exit_code == 0 else "failed"
    job.exit_code = payload.exit_code
    job.log = payload.log[-200_000:]
    job.failure_reason = payload.failure_reason[:255]
    job.finished_at = utcnow()
    host.reboot_required = payload.reboot_required
    job.last_activity_at = utcnow()
    audit.record(
        db, action="patch.job.finished", object_type="patch_job", object_id=job.id,
        after={"state": job.state, "exit_code": payload.exit_code,
               "packages": len(job.plan or []), "after_watchdog": recovered},
    )
    db.commit()
    return {"ok": True, "state": job.state}
