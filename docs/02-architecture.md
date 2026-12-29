# PatchForge — Architecture

An independent, production-oriented Linux patch management and **package repository** platform. Apache-2.0. PatchMon is a functional reference only (see `01-patchmon-analysis.md` §4).

## 1. Design principles

1. **The repository is the source of truth.** A patch run is defined as "move these hosts to the package set contained in snapshot *S*". Upstream drift cannot change what gets installed.
2. **Plan before apply, always.** Every mutation is a `PatchJob` with a persisted plan, an approver, and an outcome.
3. **Outbound-only agents.** No inbound ports on managed hosts, ever.
4. **Stateless control plane, stateful content plane.** API replicas scale horizontally; content lives in a hash-addressed store behind a dumb, fast HTTP edge.
5. **Tamper-evident by construction.** Hash-chained audit log, GPG-verified ingress, re-signed egress, signed snapshot manifests.
6. **Boring technology at the edges.** nginx + filesystem + Postgres. Exotic parts are isolated so they can be replaced.
7. **Degrade, don't fail.** If the control plane is down, hosts keep their current repo config and keep working; sync runs resume idempotently.

## 2. Component view

```
                        ┌──────────────────────────────────────────────────────────┐
   Operator browser ───▶│  Edge proxy (nginx / Caddy)  TLS, HSTS, rate-limit, CSP  │
                        └───────┬───────────────────────────────┬──────────────────┘
                                │ /api, /ui                     │ /repo/**  (static, GET only)
                    ┌───────────▼───────────┐        ┌──────────▼───────────────────┐
                    │  Control plane API    │        │  Content edge (nginx)        │
                    │  FastAPI, stateless   │        │  serves published snapshots  │
                    │  JWT + RBAC + audit   │        │  Range, ETag, immutable URLs │
                    └───┬────────┬──────────┘        └──────────▲───────────────────┘
                        │        │                              │ hardlinks / symlinks
                 ┌──────▼──┐  ┌──▼───────────┐         ┌────────┴─────────┐
                 │Postgres │  │ Redis        │         │ Content store    │
                 │(state)  │  │(queue, cache)│         │ /srv/repo        │
                 └─────────┘  └──▲───────────┘         │ objects/ (sha256)│
                                 │                     │ snapshots/       │
                    ┌────────────┴──────────┐          │ pools/ (hardlink)│
                    │  Worker pool          │─────────▶└────────▲─────────┘
                    │  mirror sync, index   │                   │
                    │  gen, signing, scans  │                   │
                    └───┬───────────┬───────┘                   │
                        │           │                           │
              ┌─────────▼──┐  ┌─────▼─────────┐        ┌────────┴─────────┐
              │ Upstream   │  │ Advisory feeds│        │ Managed hosts    │
              │ mirrors    │  │ USN/OVAL/CSAF │        │ apt/dnf/apk      │
              └────────────┘  │ NVD/EPSS      │        │ + agent          │
                              └───────────────┘        └──────────────────┘
```

**Data flow, patch lifecycle**

1. Agent reports inventory + configured repos (outbound HTTPS, per-host API key).
2. Server reconciles inventory, computes available updates from the *pinned baseline snapshot* of each host's repo binding — not from upstream.
3. Policy evaluation creates `PatchJob`s in `pending_approval` with a materialised plan (package, from_version, to_version, snapshot_id, CVE refs).
4. Approver (or auto-approve rule) moves the job to `approved`; the plan is frozen.
5. Scheduler dispatches to the host's agent at the maintenance window with the exact version set. Agent applies with the distro tool, streaming output.
6. Result (exit code, log, new package versions) is recorded; compliance state recomputed; audit entry hash-chained.
7. On failure threshold breach in a ring, the rollout halts and remaining jobs are cancelled.

## 3. Technology stack (and why)

| Concern | Choice | Rationale / alternative considered |
|---|---|---|
| API | **Python 3.12 + FastAPI + SQLAlchemy 2.0 + Pydantic v2** | Fast to build, strong typing via Pydantic, OpenAPI for free; team-friendly. Go would be leaner at runtime but slower to extend. |
| DB | **PostgreSQL 16/17** | JSONB for plans/audit payloads, partitioning for `audit_log`, mature. SQLite for single-node dev only. |
| Queue | **Redis 7 + RQ/ARQ** (Phase 1: in-process APScheduler) | Mirror sync is I/O-bound; needs retries and visibility. Celery was rejected as heavy. |
| Content | **Filesystem store, SHA-256 addressed + hardlink pools** | No S3 dependency for air-gapped sites. S3/MinIO backend behind the same interface if wanted. |
| Debian index/snapshot | **aptly** (CLI, driven by the worker) | Handles `Release`/`Packages`, publishing, snapshotting, GPG. Reprepro is an alternative; aptly's snapshot model matches ours. |
| RPM index | **createrepo_c** + `modifyrepo_c` | Standard, fast, `repomd.xml` + `updateinfo` support. |
| Alpine | `apk index` (apk-tools) | Native. |
| Signing | **GPG detached signatures**, key material outside the DB (`/run/secrets` or KMS) | Re-sign with an internal key so hosts only trust *us*, not 40 upstreams. |
| Web UI | **Single-page app** (React or vanilla + TypeScript) served statically | Served by the API in dev, by the edge in prod. Ships as a static bundle → CDN-able. |
| Agent | **Python (single file, stdlib + `requests`)**, optional Go build later | Installs on any distro with Python 3.8+; no compiler needed on target. |
| Auth | JWT access (15 min) + rotating refresh, Argon2id, TOTP, OIDC (Authlib) | Same envelope as PatchMon but standards-first (OIDC discovery, PKCE). |
| Observability | OpenTelemetry → Prometheus + Loki; `/healthz`, `/metrics` | Needed to prove "patching is working" not just "service is up". |
| Packaging | Docker Compose (single node) → Helm chart (k8s) | Compose is the supported path for ≤500 hosts; Helm for scale-out. |

## 4. Data model (core)

```sql
-- identity & access
roles(id, name, permissions jsonb)                     -- permissions are versioned strings
users(id, email citext unique, password_hash, role_id, totp_secret_enc,
      is_active, last_login_at, created_at)
role_bindings(id, user_id, role_id, scope_group_id)    -- group-scoped RBAC (ABAC-lite)

-- fleet
host_groups(id, name, parent_id, description)          -- tree; a host belongs to one group
hosts(id uuid, hostname, fqdn, os_family, os_version, kernel, arch,
      group_id, api_key_hash, enrollment_state, agent_version,
      last_seen_at, reboot_required, labels jsonb, created_at)
enrollment_tokens(id, host_id, token_hash, expires_at, used_at, created_by_ip)

-- packages & repos
repositories(id, name, ecosystem, upstream_url, dist, components, archs,
             gpg_key_url, trust_mode, is_mirrored, publish_path, status)
snapshots(id, repository_id, seq, created_at, manifest_sha256, size_bytes,
          package_count, state, retention_until, notes)
host_repo_bindings(host_id, repository_id, snapshot_id, priority)  -- pinned baseline
packages(id, ecosystem, name, arch, summary)
host_packages(host_id, package_id, installed_version, available_version,
              repo_id, is_security, first_seen, last_seen,
              PRIMARY KEY (host_id, package_id))
sync_runs(id, repository_id, started_at, finished_at, state,
          bytes_in, packages_added, packages_removed, log, error)

-- patching
patch_policies(id, name, group_id, cron, security_only, require_approval,
               auto_approve_cves, ring_strategy, max_concurrency,
               failure_threshold_pct, reboot_policy, window_start, window_end)
patch_jobs(id, policy_id, host_id, snapshot_id, state, plan jsonb,
           requested_by, approved_by, approved_at, started_at, finished_at,
           exit_code, log, failure_reason)
job_packages(job_id, name, from_version, to_version, is_security, cve_ids jsonb)

-- evidence
audit_log(id bigserial, ts, actor_id, actor_ip, action, object_type, object_id,
          before jsonb, after jsonb, request_id, prev_hash, entry_hash)
notifications(id, channel, severity, payload, state, sent_at)
```

Notes: `audit_log` is append-only (revoked `UPDATE`/`DELETE` for the app role) and **hash-chained** — `entry_hash = sha256(prev_hash || canonical_json(entry))`, so any deletion or edit breaks the chain and is detected by `GET /api/v1/audit/verify`.

## 5. Repository & caching subsystem (the critical requirement)

### 5.1 Two modes per upstream repository

| Mode | What it does | Use when |
|---|---|---|
| **Mirror** | Full copy of the configured dist/components/archs, re-indexed and re-signed locally. Authoritative, offline-capable. | Production fleets, air-gapped sites, compliance evidence |
| **Proxy-cache** | Transparent HTTP cache in front of upstream (nginx `proxy_cache` / apt-cacher-ng / squid), only fetched objects stored. | Thousands of hosts, long tail of repos, fast onboarding |

Both write into the same **content store** so a repo can start as proxy-cache and be promoted to a full mirror without changing host configuration.

### 5.2 Content store layout

```
/srv/repo/
  objects/sha256/ab/cdef…            # immutable, one file per package, named by digest
  pools/<repo-slug>/<pkg>_<ver>_<arch>.deb   # hardlink into objects/ (no double storage)
  snapshots/<repo-slug>/<seq>.<ts>/  # dists/jammy/Release, Packages.gz, Pool/ (symlinks|hardlinks)
  published/<repo-slug>/current -> snapshots/<repo-slug>/<seq>.<ts>/   # atomic symlink flip
  manifests/<snapshot-id>.json       # {path: sha256} + package list + upstream etag
  keys/<repo-slug>.asc               # internal public key served to hosts
```

* **Atomic publish**: build into a new snapshot dir, then `rename(2)` the `current` symlink. Hosts never see a half-synced tree.
* **Dedupe**: a package appearing in 6 snapshots costs one copy (hardlink); `du` shows it once.
* **Immutability**: snapshot dirs are `chmod a-w`; retention deletes only unreferenced snapshots.

### 5.3 Sync pipeline (idempotent, resumable)

```
1. fetch upstream Release/InRelease + Release.gpg        → GPG verify against pinned key
2. compare Packages.xz / repomd.xml etag+sha256          → skip unchanged indexes
3. download missing pool entries (bounded concurrency)   → write to tmp, hash, fsync
4. verify: per-file hash in index + GPG `Release` sig    → reject on mismatch, alert
5. build new snapshot dir: hardlink from pools/          → generate Packages/repomd
6. re-sign locally (Release.gpg / repomd.xml.asc)        → sign with repo key, publish key
7. write manifest (path→sha256, package list)            → store manifest hash in DB
8. fsync dirs → atomic symlink flip → mark snapshot live → emit audit event
9. retention sweep (age/keep-N, never drop a pinned one)
```

Failure handling: any step failure leaves the previous `current` untouched; the run is marked `failed` with the exact stage; retries are safe because steps 1–5 are content-addressed.

### 5.4 Signature & integrity model

* Ingress: upstream signature verified (`gpg --verify`) against a **pinned key fingerprint stored in DB**, not a key URL fetched at runtime — this blocks key-substitution attacks.
* Transport: HTTPS required for upstream fetches; plain HTTP upstreams allowed only with `trust_mode=signed-only` and produce a compliance warning (closing PatchMon's HTTP-repo blind spot at the policy layer rather than the UI layer).
* Egress: hosts trust **our** key only. Host bootstrap installs `/etc/apt/keyrings/patchforge.gpg` (or `.repo` `gpgkey=`) and points `sources.list` at `https://patchforge.local/repo/<slug>/`.
* Manifest pinning: `snapshots.manifest_sha256` is recorded in the job plan; the agent verifies the served `Release` hash matches the plan before installing (catches a compromised edge).
* Retention: `keep_last_n` + `keep_days` + `never_drop_pinned` (snapshots referenced by an active or recent job).

### 5.5 Air-gapped operation

`GET /api/v1/bundles/{snapshot_id}/export` produces a signed tarball: packages, indexes, `manifest.json`, `manifest.sig`, and an import script. On the isolated side, `POST /api/v1/bundles/import` verifies signature + per-file hashes before ingesting into the content store and creating a local snapshot. Verification failures abort the import atomically. Transport is whatever the site allows (USB, diode, S3-on-prem).

This is the capability PatchMon claims ("air-gapped support") but cannot deliver, because it has no package content plane.

## 6. Patching engine

**Plan materialisation** (`services/planner.py`): for each host, diff `host_packages` against the snapshot manifest → candidate set → policy filters (security-only, CVE threshold, allow/deny lists, reboot policy) → ordered plan. Any candidate whose target version is absent from the snapshot manifest is dropped with `reason=not_in_snapshot` — structurally impossible to plan against a moving mirror.

**Rings**: `ring_strategy` = `canary(1) → wave1(10%) → wave2(50%) → fleet`. Each wave waits for the previous wave's success rate ≥ `(100 - failure_threshold_pct)` before dispatch; otherwise the rollout halts and open jobs move to `cancelled` with `halted_by=ring_gate`.

**Execution**: agent receives `{job_id, snapshot_id, packages:[{name,to_version}], verify:{manifest_sha256}}`; validates names against `^[a-z0-9][a-z0-9+.\-]{1,63}$`, refuses anything not in the plan, runs the distro command with retries disabled and non-interactive env, streams stdout, reports final package versions.

**Rollback**: `POST /jobs/{id}/rollback` creates a new job pinned to the *previous* snapshot with a downgrade plan (`apt-get install pkg=ver`, `dnf downgrade`), same approval trail. Rollback is itself a job — never a special path with less auditing.

## 7. Security posture

| Area | Control |
|---|---|
| Identity | Argon2id, 12+ char policy or OIDC; TOTP/WebAuthn MFA; short-lived JWT + rotating refresh with reuse detection |
| Authorisation | Permission strings checked server-side per route; group-scoped role bindings; **two-person rule** for `production` groups (approver ≠ requester) |
| Agent auth | Per-host API key (random 32 bytes, stored as SHA-256), single-use 15-min enrollment tokens bound to host label + optional IP allowlist, optional mTLS |
| Transport | TLS 1.2+, HSTS, no plaintext agent traffic; signed policy payloads with `nonce` + `ts` to prevent replay |
| Input | Pydantic validation everywhere; package/version strings allowlisted; no `shell=True`; subprocess argv arrays; SSRF guard on upstream URLs (scheme, no link-local/metadata IPs) |
| Secrets | Env/file (`/run/secrets`), never in DB or images; GPG private keys 0600, passphrase-protected, optional KMS |
| Audit | Append-only hash-chained log, request IDs, actor IP, before/after; `/audit/verify` endpoint; export to SIEM (syslog/HTTP) |
| Supply chain | Pinned base images, SBOM (syft), image signing (cosign), dependency scanning in CI, `pip --require-hashes` |
| Hardening | Non-root containers, read-only rootfs, dropped caps, seccomp; agent sudoers limited to exact binary+args |
| Rate limits | Per-token and per-IP on auth and agent endpoints; global concurrency caps on sync |

## 8. Scale & reliability

* API: N stateless replicas behind the edge; sessions in Redis; DB pool per replica.
* Content: filesystem for ≤5 TB, S3/MinIO beyond; nginx `sendfile` + `open_file_cache`; byte-range for `apt` resume.
* Worker: one queue per repo slug (`sync:<slug>`) so a slow mirror cannot starve the others; idempotent runs allow safe restart mid-sync.
* Fleet sizing guide: 1 vCPU / 1 GB per ~2 000 hosts for the API; mirror disk ≈ upstream repo size × (1 + 0.15 per retained snapshot); a full Ubuntu `jammy`+`jammy-security`+`universe` mirror ≈ 300–600 GB — size the volume accordingly or mirror selectively (this is what retention and component scoping are for).
* Backup: Postgres dump + content store is *rebuildable* from upstream except snapshots you must keep as evidence → back up `manifests/` + `objects/` for retention-locked snapshots only.

## 9. Deployment topology options

1. **Single node (lab / ≤200 hosts)** — Docker Compose: edge, api, worker, postgres, redis, content volume. 4 vCPU / 8 GB / 500 GB.
2. **Split content plane (≤2 000 hosts)** — API+DB on a small VM; content store on dedicated storage served by its own nginx; workers near the storage.
3. **DMZ + internal** — edge in DMZ serving `/repo` and `/api` for agents; worker and DB internal only.
4. **Air-gapped** — full stack internal, bundles imported from a connected staging instance.

## 10. Extensibility

* **Adapters**: `EcosystemAdapter` interface (`sync`, `parse_index`, `plan`, `apply`, `downgrade`) — deb/rpm/apk today, Windows later.
* **Feed adapters**: `AdvisoryFeed` (`fetch`, `normalise` → CVE records).
* **Events**: outbox table → webhooks/Redis streams for SIEM, ticketing, chat.
* **Policy as code**: `GET/PUT /api/v1/policies/{id}/export.yaml` so patches can be reviewed in Git.
