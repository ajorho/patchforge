"""ORM models. Postgres is the target; SQLite is supported for dev.

Conventions:
  * UUID primary keys stored as text (portable across SQLite/Postgres).
  * All timestamps are timezone-aware UTC.
  * JSON columns are used for plans/labels/payloads that are read as a whole.
"""
from __future__ import annotations

import datetime as dt
import uuid
from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.types import TypeDecorator

from .db import Base


def uid() -> str:
    return str(uuid.uuid4())


def utcnow() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


class UTCDateTime(TypeDecorator):
    """Timezone-aware UTC datetimes on every backend.

    SQLite silently drops tzinfo while Postgres keeps it, which makes any Python
    comparison between a loaded column and `utcnow()` raise
    ``TypeError: can't compare offset-naive and offset-aware datetimes``. Storing
    naive UTC and re-attaching UTC on load makes both backends behave identically,
    so call sites never have to care which database they are running on.
    """

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=dt.timezone.utc)
        return value.astimezone(dt.timezone.utc)

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        return value if value.tzinfo else value.replace(tzinfo=dt.timezone.utc)


class Role(Base):
    __tablename__ = "roles"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    name: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    permissions: Mapped[list[str]] = mapped_column(JSON, default=list, nullable=False)
    is_builtin: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)


class User(Base):
    __tablename__ = "users"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    email: Mapped[str] = mapped_column(String(255), unique=True, nullable=False, index=True)
    display_name: Mapped[str] = mapped_column(String(128), default="")
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    role_id: Mapped[str] = mapped_column(ForeignKey("roles.id"), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    totp_secret: Mapped[str | None] = mapped_column(String(255))
    created_at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow)
    last_login_at: Mapped[dt.datetime | None] = mapped_column(UTCDateTime)

    role: Mapped[Role] = relationship(lazy="joined")


class HostGroup(Base):
    __tablename__ = "host_groups"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    name: Mapped[str] = mapped_column(String(128), unique=True, nullable=False)
    parent_id: Mapped[str | None] = mapped_column(ForeignKey("host_groups.id"))
    description: Mapped[str] = mapped_column(Text, default="")
    # "production" groups enforce the two-person rule and stricter policies.
    is_production: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)


class Host(Base):
    __tablename__ = "hosts"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    hostname: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    fqdn: Mapped[str] = mapped_column(String(255), default="")
    os_family: Mapped[str] = mapped_column(String(32), default="unknown")  # deb|rpm|apk|unknown
    os_version: Mapped[str] = mapped_column(String(64), default="")
    kernel: Mapped[str] = mapped_column(String(128), default="")
    arch: Mapped[str] = mapped_column(String(32), default="")
    group_id: Mapped[str | None] = mapped_column(ForeignKey("host_groups.id"))
    api_key_hash: Mapped[str] = mapped_column(String(128), default="", nullable=False)
    agent_version: Mapped[str] = mapped_column(String(32), default="")
    last_seen_at: Mapped[dt.datetime | None] = mapped_column(UTCDateTime)
    reboot_required: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    labels: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    created_at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow)

    group: Mapped[HostGroup | None] = relationship(lazy="joined")
    packages: Mapped[list["HostPackage"]] = relationship(
        back_populates="host", cascade="all, delete-orphan"
    )


class EnrollmentToken(Base):
    __tablename__ = "enrollment_tokens"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    host_id: Mapped[str] = mapped_column(ForeignKey("hosts.id", ondelete="CASCADE"))
    token_hash: Mapped[str] = mapped_column(String(128), nullable=False)
    expires_at: Mapped[dt.datetime] = mapped_column(UTCDateTime, nullable=False)
    used_at: Mapped[dt.datetime | None] = mapped_column(UTCDateTime)
    created_by: Mapped[str | None] = mapped_column(String(36))
    created_ip: Mapped[str] = mapped_column(String(64), default="")


class Repository(Base):
    __tablename__ = "repositories"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    name: Mapped[str] = mapped_column(String(128), unique=True, nullable=False)
    ecosystem: Mapped[str] = mapped_column(String(16), nullable=False)  # deb|rpm|apk
    upstream_url: Mapped[str] = mapped_column(String(512), nullable=False)
    dist: Mapped[str] = mapped_column(String(128), default="")       # jammy / el9 / v3.20
    components: Mapped[str] = mapped_column(String(255), default="main")
    archs: Mapped[str] = mapped_column(String(128), default="amd64")
    gpg_key_fingerprint: Mapped[str] = mapped_column(String(64), default="")
    trust_mode: Mapped[str] = mapped_column(String(24), default="signed")  # signed|insecure-warn
    mode: Mapped[str] = mapped_column(String(24), default="mirror")        # mirror|proxy-cache
    publish_slug: Mapped[str] = mapped_column(String(128), unique=True, nullable=False)
    status: Mapped[str] = mapped_column(String(24), default="active")
    schedule_cron: Mapped[str] = mapped_column(String(64), default="0 3 * * *")
    size_bytes: Mapped[int] = mapped_column(BigInteger, default=0)
    last_sync_at: Mapped[dt.datetime | None] = mapped_column(UTCDateTime)
    created_at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow)

    snapshots: Mapped[list["Snapshot"]] = relationship(
        back_populates="repository", cascade="all, delete-orphan"
    )


class Snapshot(Base):
    """An immutable, signed view of a repository at a point in time."""

    __tablename__ = "snapshots"
    __table_args__ = (UniqueConstraint("repository_id", "seq", name="uq_snapshot_seq"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    repository_id: Mapped[str] = mapped_column(ForeignKey("repositories.id", ondelete="CASCADE"))
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow)
    manifest_sha256: Mapped[str] = mapped_column(String(64), default="")
    size_bytes: Mapped[int] = mapped_column(BigInteger, default=0)
    package_count: Mapped[int] = mapped_column(Integer, default=0)
    state: Mapped[str] = mapped_column(String(24), default="building")  # building|live|retired
    retention_until: Mapped[dt.datetime | None] = mapped_column(UTCDateTime)
    notes: Mapped[str] = mapped_column(Text, default="")

    repository: Mapped[Repository] = relationship(back_populates="snapshots")


class HostRepoBinding(Base):
    """Which snapshot of which repository a host is pinned to."""

    __tablename__ = "host_repo_bindings"
    host_id: Mapped[str] = mapped_column(
        ForeignKey("hosts.id", ondelete="CASCADE"), primary_key=True
    )
    repository_id: Mapped[str] = mapped_column(
        ForeignKey("repositories.id", ondelete="CASCADE"), primary_key=True
    )
    snapshot_id: Mapped[str | None] = mapped_column(ForeignKey("snapshots.id"))
    priority: Mapped[int] = mapped_column(Integer, default=500)


class Package(Base):
    __tablename__ = "packages"
    __table_args__ = (UniqueConstraint("ecosystem", "name", "arch", name="uq_package"),)
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    ecosystem: Mapped[str] = mapped_column(String(16), nullable=False)
    name: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    arch: Mapped[str] = mapped_column(String(32), default="")
    summary: Mapped[str] = mapped_column(Text, default="")


class HostPackage(Base):
    __tablename__ = "host_packages"
    host_id: Mapped[str] = mapped_column(
        ForeignKey("hosts.id", ondelete="CASCADE"), primary_key=True
    )
    package_id: Mapped[str] = mapped_column(
        ForeignKey("packages.id", ondelete="CASCADE"), primary_key=True
    )
    installed_version: Mapped[str] = mapped_column(String(255), default="")
    available_version: Mapped[str | None] = mapped_column(String(255))
    repo_id: Mapped[str | None] = mapped_column(String(36))
    # The package's own repository label as apt reports it, e.g.
    # "Ubuntu:24.04/noble-updates, Ubuntu:24.04/noble-security [amd64]".
    # It used to be written into repo_id (36 chars), which Postgres rejects and
    # SQLite silently accepts — so it only ever broke in production.
    repo_origin: Mapped[str] = mapped_column(String(160), default="")
    is_security: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    first_seen: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow)
    last_seen: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow)

    host: Mapped[Host] = relationship(back_populates="packages")
    package: Mapped[Package] = relationship(lazy="joined")


class SyncRun(Base):
    __tablename__ = "sync_runs"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    repository_id: Mapped[str] = mapped_column(ForeignKey("repositories.id", ondelete="CASCADE"))
    started_at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow)
    finished_at: Mapped[dt.datetime | None] = mapped_column(UTCDateTime)
    state: Mapped[str] = mapped_column(String(24), default="running")
    stage: Mapped[str] = mapped_column(String(48), default="init")
    bytes_in: Mapped[int] = mapped_column(BigInteger, default=0)
    packages_added: Mapped[int] = mapped_column(Integer, default=0)
    packages_removed: Mapped[int] = mapped_column(Integer, default=0)
    snapshot_id: Mapped[str | None] = mapped_column(String(36))
    log: Mapped[str] = mapped_column(Text, default="")
    error: Mapped[str] = mapped_column(Text, default="")


class PatchPolicy(Base):
    __tablename__ = "patch_policies"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    name: Mapped[str] = mapped_column(String(128), unique=True, nullable=False)
    group_id: Mapped[str | None] = mapped_column(ForeignKey("host_groups.id"))
    cron: Mapped[str] = mapped_column(String(64), default="0 2 * * 6")
    security_only: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    require_approval: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    ring_strategy: Mapped[str] = mapped_column(String(32), default="canary,wave1,wave2,fleet")
    max_concurrency: Mapped[int] = mapped_column(Integer, default=10)
    failure_threshold_pct: Mapped[int] = mapped_column(Integer, default=10)
    reboot_policy: Mapped[str] = mapped_column(String(24), default="never")  # never|if-required|always
    window_start: Mapped[str] = mapped_column(String(5), default="02:00")
    window_end: Mapped[str] = mapped_column(String(5), default="05:00")
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow)


class PatchJob(Base):
    __tablename__ = "patch_jobs"
    __table_args__ = (Index("ix_jobs_state_created", "state", "created_at"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    policy_id: Mapped[str | None] = mapped_column(ForeignKey("patch_policies.id"))
    host_id: Mapped[str] = mapped_column(ForeignKey("hosts.id", ondelete="CASCADE"))
    snapshot_id: Mapped[str | None] = mapped_column(ForeignKey("snapshots.id"))
    state: Mapped[str] = mapped_column(String(24), default="pending_approval", nullable=False)
    plan: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    blocked: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    requested_by: Mapped[str | None] = mapped_column(String(36))
    approved_by: Mapped[str | None] = mapped_column(String(36))
    approved_at: Mapped[dt.datetime | None] = mapped_column(UTCDateTime)
    started_at: Mapped[dt.datetime | None] = mapped_column(UTCDateTime)
    # last sign of life during a run: a silent job is an abandoned job
    last_activity_at: Mapped[dt.datetime | None] = mapped_column(UTCDateTime)
    finished_at: Mapped[dt.datetime | None] = mapped_column(UTCDateTime)
    exit_code: Mapped[int | None] = mapped_column(Integer)
    log: Mapped[str] = mapped_column(Text, default="")
    failure_reason: Mapped[str] = mapped_column(String(255), default="")
    created_at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow)

    host: Mapped[Host] = relationship(lazy="joined")


class Setting(Base):
    """Instance-wide configuration an administrator can change without a restart."""

    __tablename__ = "settings"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(String(1024), default="")
    updated_at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow)


class AuditLog(Base):
    """Append-only, hash-chained evidence trail.

    `ts` is stored as an ISO-8601 string on purpose: the hash covers the
    timestamp, and a datetime round-trip through different database drivers is
    not guaranteed to preserve offset/precision byte-for-byte.
    """

    __tablename__ = "audit_log"
    id: Mapped[int] = mapped_column(BigInteger().with_variant(Integer, "sqlite"), primary_key=True, autoincrement=True)
    ts: Mapped[str] = mapped_column(String(32), default=lambda: utcnow().isoformat(timespec="seconds"), index=True)
    actor_id: Mapped[str | None] = mapped_column(String(36))
    actor_email: Mapped[str] = mapped_column(String(255), default="")
    actor_role: Mapped[str] = mapped_column(String(48), default="")
    actor_ip: Mapped[str] = mapped_column(String(64), default="")
    method: Mapped[str] = mapped_column(String(8), default="")
    path: Mapped[str] = mapped_column(String(255), default="")
    severity: Mapped[str] = mapped_column(String(12), default="info")  # info|warn|critical
    summary: Mapped[str] = mapped_column(String(400), default="")
    entity_label: Mapped[str] = mapped_column(String(255), default="")
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    object_type: Mapped[str] = mapped_column(String(48), default="")
    object_id: Mapped[str] = mapped_column(String(64), default="")
    before: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    after: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    request_id: Mapped[str] = mapped_column(String(64), default="")
    prev_hash: Mapped[str] = mapped_column(String(64), default="")
    entry_hash: Mapped[str] = mapped_column(String(64), nullable=False)


class Notification(Base):
    __tablename__ = "notifications"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    channel: Mapped[str] = mapped_column(String(32), default="inapp")
    severity: Mapped[str] = mapped_column(String(16), default="info")
    title: Mapped[str] = mapped_column(String(255), default="")
    body: Mapped[str] = mapped_column(Text, default="")
    state: Mapped[str] = mapped_column(String(16), default="new")
    created_at: Mapped[dt.datetime] = mapped_column(UTCDateTime, default=utcnow)
