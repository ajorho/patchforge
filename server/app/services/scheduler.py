"""Policy and repository scheduling.

Nothing in this platform used to fire on its own: ``PatchPolicy.cron`` and
``Repository.schedule_cron`` were stored and never read, so "scheduled patching"
meant an operator clicking Plan. This loop evaluates both once a minute.

Design decisions worth keeping:

* **One interval job, cron recomputed every tick.** Per-policy CronTriggers are
  derived from the stored expression on each pass, so editing a schedule takes
  effect immediately — no re-registration, no restart, no stale trigger.
* **Automation never bypasses approval.** Scheduled runs go through
  ``planner.create_jobs``, which honours ``require_approval``; a scheduled job
  therefore lands in the approval queue exactly like a manual one. Automation
  must not become a way around the two-person rule.
* **A restart must not double-run a policy.** ``_last`` is in memory, so a
  process restart forgets when a policy last fired; the recent-job guard makes
  that harmless by refusing to schedule a second run inside the window.
* **Long work is not done in the tick.** Repository syncs shell out to aptly and
  can run for hours; they go to a daemon thread with their own session so the
  next tick still fires on time.
"""
from __future__ import annotations

import datetime as dt
import logging
import threading

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger
from sqlalchemy import select

from .. import audit
from ..db import SessionLocal
from ..models import Host, PatchJob, PatchPolicy, Repository, utcnow
from . import mirror, planner

log = logging.getLogger("patchforge.scheduler")

TICK_SECONDS = 60
DOUBLE_FIRE_GUARD_MIN = 10
STALE_RUNNING_MINUTES = 15

_sched: BackgroundScheduler | None = None
_last: dict[str, dt.datetime] = {}


def _cron_due(expr: str, last: dt.datetime | None, now: dt.datetime) -> bool:
    """True when ``expr`` fires between the previous tick and ``now``.

    Local wall clock, not UTC: an operator who writes ``0 2 * * 6`` means 2 AM
    where the lab is, and a schedule silently shifted by the UTC offset would be
    a bug they could only find by reading logs at the right hour.

    Two traps this function exists to survive:
    * ``get_next_fire_time(base, base)`` always returns a time *after* ``base``,
      so ``base`` must never be ``now`` — that makes the answer always in the
      future and the policy never fires. ``base`` is the previous tick.
    * APScheduler hands back timezone-aware datetimes; comparing those to a naive
      ``datetime.now()`` raises TypeError inside a background thread, where the
      only symptom is "nothing ever runs".
    """
    if not expr:
        return False
    try:
        trigger = CronTrigger.from_crontab(expr)
        base = last or (now - dt.timedelta(seconds=TICK_SECONDS))
        nxt = trigger.get_next_fire_time(base, base)
        if nxt is None:
            return False
        if nxt.tzinfo is not None:
            nxt = nxt.astimezone().replace(tzinfo=None)
        return base < nxt <= now
    except (ValueError, TypeError) as exc:
        log.warning("cron %r unusable (%s) — skipped", expr, exc)
        return False


def _target_hosts(db, policy: PatchPolicy) -> list[Host]:
    stmt = select(Host)
    if policy.group_id:
        stmt = stmt.where(Host.group_id == policy.group_id)
    return list(db.execute(stmt).scalars().all())


def _recent_jobs(db, policy_id: str) -> int:
    since = utcnow() - dt.timedelta(minutes=DOUBLE_FIRE_GUARD_MIN)
    rows = db.execute(
        select(PatchJob.id).where(
            PatchJob.policy_id == policy_id, PatchJob.created_at >= since
        ).limit(1)
    ).all()
    return len(rows)


def _sync_repo_async(repo_id: str, label: str) -> None:
    def work() -> None:
        with SessionLocal() as db:
            repo = db.get(Repository, repo_id)
            if repo is None:
                return
            try:
                mirror.sync_repository(db, repo, request_id="scheduler")
                db.commit()
                log.info("scheduled sync finished: %s", label)
            except Exception:  # noqa: BLE001 - a failing repo must not kill anything
                db.rollback()
                log.exception("scheduled sync failed: %s", label)

    threading.Thread(target=work, daemon=True, name=f"pf-sync-{repo_id[:8]}").start()


def reap_stale(db) -> int:
    """Fail runs that have gone silent.

    A job whose agent died, or whose apt is blocked on a lock or a prompt, would
    otherwise sit in `running` forever: no log, no error, no end — exactly the
    "running for 15 minutes with an empty live log" experience. The agent posts a
    log chunk every couple of seconds while it works, so silence is the signal.
    A late result from the agent still overrides this verdict, because the agent
    knows what actually happened.
    """
    now = utcnow()
    cutoff = now - dt.timedelta(minutes=STALE_RUNNING_MINUTES)
    jobs = db.execute(
        select(PatchJob).where(PatchJob.state == "running")
    ).scalars().all()
    reaped = 0
    for job in jobs:
        last = job.last_activity_at or job.started_at
        if last is None:
            continue
        if last.tzinfo is None:            # rows written before UTCDateTime existed
            last = last.replace(tzinfo=dt.timezone.utc)
        if last > cutoff:
            continue
        job.state = "failed"
        job.finished_at = now
        job.failure_reason = (
            f"no progress for {STALE_RUNNING_MINUTES} minutes — the run was abandoned "
            "(agent crash, apt lock or a hung prompt). Check journalctl -u patchforge-agent "
            "on the host; the agent's own result will override this if it is still alive."
        )[:255]
        audit.record(
            db, action="patch.job.abandoned", object_type="patch_job", object_id=job.id,
            after={"last_activity": last.isoformat(timespec="seconds")},
        )
        reaped += 1
    if reaped:
        db.commit()
    return reaped


def _tick() -> None:
    now = dt.datetime.now()

    with SessionLocal() as db:
        try:
            reaped = reap_stale(db)
            if reaped:
                log.info("watchdog: failed %d abandoned run(s)", reaped)
        except Exception:  # noqa: BLE001 - the watchdog must never stop the loop
            db.rollback()
            log.exception("watchdog failed")
        for policy in db.execute(
            select(PatchPolicy).where(PatchPolicy.enabled.is_(True))
        ).scalars().all():
            key = f"policy:{policy.id}"
            if not _cron_due(policy.cron, _last.get(key), now):
                continue
            _last[key] = now
            if _recent_jobs(db, policy.id):
                log.info("policy %s already ran recently — skipping this tick", policy.name)
                continue
            hosts = _target_hosts(db, policy)
            if not hosts:
                log.info("policy %s matched no hosts", policy.name)
                continue
            try:
                jobs = planner.create_jobs(
                    db, policy=policy, hosts=hosts, actor_id=None, actor_ip="scheduler"
                )
                audit.record(
                    db, action="policy.scheduled_run", object_type="patch_policy",
                    object_id=policy.id, actor_ip="scheduler", entity_label=policy.name,
                    after={"jobs": len(jobs), "hosts": len(hosts), "cron": policy.cron},
                )
                db.commit()
                log.info("policy %s scheduled %d job(s) for %d host(s)",
                         policy.name, len(jobs), len(hosts))
            except Exception:  # noqa: BLE001
                db.rollback()
                log.exception("policy %s failed to schedule", policy.name)

        for repo in db.execute(select(Repository)).scalars().all():
            key = f"repo:{repo.id}"
            if not _cron_due(repo.schedule_cron, _last.get(key), now):
                continue
            _last[key] = now
            if repo.mode == "proxy-cache":
                continue          # nothing to fetch; serving is on demand
            _sync_repo_async(repo.id, repo.publish_slug)


def start() -> None:
    global _sched
    if _sched is not None:
        return
    _sched = BackgroundScheduler(daemon=True)
    _sched.add_job(
        _tick, IntervalTrigger(seconds=TICK_SECONDS), id="tick",
        max_instances=1, coalesce=True,
        next_run_time=dt.datetime.now() + dt.timedelta(seconds=10),
    )
    _sched.start()
    log.info("scheduler started (tick %ss)", TICK_SECONDS)


def stop() -> None:
    global _sched
    if _sched is not None:
        _sched.shutdown(wait=False)
        _sched = None
        log.info("scheduler stopped")


def status() -> dict:
    return {
        "running": bool(_sched is not None and _sched.running),
        "tick_seconds": TICK_SECONDS,
        "double_fire_guard_minutes": DOUBLE_FIRE_GUARD_MIN,
        "stale_running_minutes": STALE_RUNNING_MINUTES,
        "last_fired": {k: v.isoformat(timespec="seconds") for k, v in _last.items()},
    }


def next_fire(expr: str, after: dt.datetime | None = None) -> str | None:
    """When the expression next fires — used by the API so an operator can see it."""
    if not expr:
        return None
    try:
        trigger = CronTrigger.from_crontab(expr)
    except (ValueError, TypeError):
        return None
    base = after or dt.datetime.now()
    nxt = trigger.get_next_fire_time(base, base)
    return nxt.isoformat(timespec="seconds") if nxt else None
