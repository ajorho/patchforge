"""Tamper-evident audit trail.

Each entry stores `prev_hash` (the previous entry's hash) and
`entry_hash = sha256(prev_hash || canonical_json(entry))`. Deleting, reordering or
editing any row breaks every subsequent hash, which `verify_chain()` detects and
reports with the first bad id. This is the evidence primitive auditors ask for:
"prove nobody edited the log".

Entries carry three layers so a reader can answer *who, what, where* without
joining tables at read time:

* **who** — actor id, email and role, captured from the request context at write
  time (a user may be deleted later; the log must still name them);
* **what** — action, severity, a one-line human summary and the affected entity;
* **where from** — HTTP method, path and client IP.

The extra fields are only folded into the hash when non-empty. That is deliberate:
entries written before these columns existed hash exactly as they always did, so
adding fields does not invalidate a historical chain.
"""
from __future__ import annotations

import contextvars
import hashlib
import json
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from .models import AuditLog, utcnow

GENESIS = "0" * 64

# Request-scoped facts (method, path, actor) filled by middleware and the auth
# dependency, so every audit.record() call gets them without plumbing arguments
# through a dozen call sites.
# A single mutable dict per request, not a dict *value* per context: FastAPI runs
# sync dependencies and endpoints on different threadpool threads, and a plain
# value set inside a context copy is invisible to the other thread. Mutating one
# shared object in place survives that hop.
_holder: contextvars.ContextVar[dict[str, str] | None] = contextvars.ContextVar(
    "patchforge_audit_context", default=None
)

_EXTRA_FIELDS = ("actor_email", "actor_role", "method", "path", "severity", "summary", "entity_label")

_SEVERITY_RULES = (
    (("failed", "denied", "refused", "abandoned", "broken"), "critical"),
    (("delete", "deleted", "cancel", "reject", "rollback", "hold", "disabled", "purge"), "warn"),
    (("created", "enrolled", "login", "updated", "approved", "succeeded"), "info"),
)

_SUMMARY = {
    "auth.login": "signed in",
    "auth.login_failed": "failed to sign in",
    "auth.logout": "signed out",
    "host.created": "created enrolment token for {entity}",
    "host.enrolled": "enrolled host {entity}",
    "host.updated": "updated host {entity}",
    "host.deleted": "deleted host {entity}",
    "host.refresh_requested": "requested a fresh inventory from {entity}",
    "patch.job.created": "planned a patch run for {entity}",
    "patch.job.approved": "approved the patch run for {entity}",
    "patch.job.rejected": "rejected the patch run for {entity}",
    "patch.job.started": "started patching {entity}",
    "patch.job.succeeded": "finished patching {entity}",
    "patch.job.failed": "patching failed on {entity}",
    "patch.job.cancelled": "cancelled the patch run for {entity}",
    "patch.job.rollback_created": "created a rollback run for {entity}",
    "policy.created": "created schedule {entity}",
    "policy.updated": "edited schedule {entity}",
    "policy.deleted": "deleted schedule {entity}",
    "policy.scheduled_run": "scheduled run of {entity}",
    "policy.manual_run": "ran schedule {entity} on demand",
    "repo.created": "added repository {entity}",
    "repo.updated": "edited repository {entity}",
    "repo.deleted": "deleted repository {entity}",
    "repo.synced": "synced repository {entity}",
    "repo.cache_purged": "purged the cache of {entity}",
    "user.created": "created account {entity}",
    "user.deactivated": "disabled account {entity}",
}


def begin(**values: Any) -> None:
    """Start a fresh audit context for one request (called by middleware)."""
    data: dict[str, str] = {}
    _holder.set(data)
    set_context(**values)


def context() -> dict[str, str]:
    current = _holder.get()
    return dict(current) if current else {}


def set_context(**values: Any) -> None:
    """Merge request facts into the current context — in place, see _holder."""
    current = _holder.get()
    if current is None:
        current = {}
        _holder.set(current)
    for key, value in values.items():
        if value not in (None, ""):
            current[key] = str(value)


def clear_context() -> None:
    _holder.set(None)


def severity_for(action: str) -> str:
    lowered = action.lower()
    for needles, level in _SEVERITY_RULES:
        if any(n in lowered for n in needles):
            return level
    return "info"


def summarise(action: str, entity: str, after: dict[str, Any] | None) -> str:
    """A sentence a human can read in a table, not a dotted identifier."""
    template = _SUMMARY.get(action)
    if template:
        return template.format(entity=entity or "unknown")
    readable = action.replace(".", " ").replace("_", " ")
    return f"{readable} — {entity}" if entity else readable


def _canonical(payload: dict[str, Any]) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)


def _digest(prev_hash: str, payload: dict[str, Any]) -> str:
    return hashlib.sha256((prev_hash + _canonical(payload)).encode()).hexdigest()


def _payload(row: "AuditLog" | dict[str, Any]) -> dict[str, Any]:
    """Canonical hashed payload, shared by write and verify.

    Empty extra fields are omitted so a chain written before these columns existed
    still recomputes to the same digest.
    """
    get = (lambda k: row.get(k)) if isinstance(row, dict) else (lambda k: getattr(row, k, None))
    payload: dict[str, Any] = {
        "ts": get("ts"),
        "actor_id": get("actor_id") or "",
        "actor_ip": get("actor_ip") or "",
        "action": get("action"),
        "object_type": get("object_type") or "",
        "object_id": get("object_id") or "",
        "before": get("before"),
        "after": get("after"),
        "request_id": get("request_id") or "",
    }
    for field in _EXTRA_FIELDS:
        value = get(field)
        if value not in (None, ""):
            payload[field] = value
    return payload


def _entity_label(object_type: str, object_id: str,
                  after: dict[str, Any] | None, before: dict[str, Any] | None) -> str:
    """A name a human recognises, not "host:9f2a...".

    Operators search for "ct-test01", never for a UUID, so the label is taken from
    the payload when it carries a name and falls back to type:id.
    """
    for source in (after, before):
        if isinstance(source, dict):
            for key in ("hostname", "host", "name", "email", "publish_slug", "alias"):
                value = source.get(key)
                if isinstance(value, str) and value.strip():
                    return value.strip()[:255]
    return f"{object_type}:{object_id}".strip(":")


def record(
    db: Session,
    *,
    action: str,
    object_type: str = "",
    object_id: str = "",
    actor_id: str | None = None,
    actor_ip: str = "",
    before: dict[str, Any] | None = None,
    after: dict[str, Any] | None = None,
    request_id: str = "",
    entity_label: str = "",
    summary: str = "",
    severity: str = "",
    commit: bool = False,
) -> AuditLog:
    """Append one entry. Caller commits (usually as part of a larger transaction)."""
    last = db.execute(
        select(AuditLog).order_by(AuditLog.id.desc()).limit(1).with_for_update()
    ).scalar_one_or_none()
    prev_hash = last.entry_hash if last else GENESIS

    ctx = context()
    ts = utcnow().isoformat(timespec="microseconds")
    entity = entity_label or _entity_label(object_type, object_id, after, before)

    entry = AuditLog(
        ts=ts,
        actor_id=actor_id or ctx.get("actor_id") or None,
        actor_email=ctx.get("actor_email", ""),
        actor_role=ctx.get("actor_role", ""),
        actor_ip=actor_ip or ctx.get("actor_ip", ""),
        method=ctx.get("method", ""),
        path=ctx.get("path", "")[:255],
        action=action,
        object_type=object_type,
        object_id=object_id,
        severity=severity or severity_for(action),
        summary=(summary or summarise(action, entity, after))[:400],
        entity_label=entity[:255],
        before=before,
        after=after,
        request_id=request_id or ctx.get("request_id", ""),
        prev_hash=prev_hash,
    )
    entry.entry_hash = _digest(prev_hash, _payload(entry))
    db.add(entry)
    db.flush()
    if commit:
        db.commit()
    return entry


def verify_chain(db: Session, limit: int = 50_000) -> dict[str, Any]:
    rows = db.execute(select(AuditLog).order_by(AuditLog.id.asc()).limit(limit)).scalars().all()
    prev = GENESIS
    for row in rows:
        if row.prev_hash != prev:
            return {"ok": False, "checked": len(rows), "broken_at": row.id,
                    "reason": "prev_hash mismatch"}
        if _digest(prev, _payload(row)) != row.entry_hash:
            return {"ok": False, "checked": len(rows), "broken_at": row.id,
                    "reason": "entry_hash mismatch"}
        prev = row.entry_hash
    return {"ok": True, "checked": len(rows), "head": prev, "truncated": len(rows) >= limit}
