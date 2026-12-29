# PatchForge — Phased Implementation Roadmap

Each phase ends with **exit criteria** that are demonstrable, not aspirational. Scope is deliberately vertical (a thin end-to-end slice per phase) so the platform is usable after Phase 2, not after Phase 6.

## Phase 0 — Foundations (week 1)

* Repo scaffolding, Apache-2.0 licence + NOTICE, `docs/`, ADR log, CI (ruff, mypy, pytest, bandit, trivy, SBOM).
* `docker-compose.yml` (edge, api, worker, postgres, redis, content volume), `.env.example`, one-command bootstrap.
* Data model + migrations (Alembic), seed data, health endpoints, structured logging, request IDs.

**Exit:** `docker compose up` on a clean host → login works, `/healthz` green, migrations applied, no default credentials reachable.

## Phase 1 — Core inventory & identity (weeks 2–4)

* Auth: Argon2id, JWT + refresh, TOTP, session list/revoke; RBAC roles (viewer/operator/approver/admin) with group scoping.
* Hosts: groups (tree), enrollment tokens (single-use, TTL, bound), per-host API keys, host detail.
* Agent (Python single file): OS/kernel/arch detection, `dpkg-query`/`rpm -qa`/`apk info` inventory, available updates via `apt-get -s upgrade`/`dnf check-update`/`apk version -l '<'`, repo config parsing; outbound HTTPS report, staggered, offline-tolerant (spooled).
* Audit log with hash chain + `/audit/verify`.
* UI: dashboard skeleton, hosts list/detail, inventory search, audit viewer.

**Exit:** 20 heterogeneous hosts enrolled via one-liners; inventory + pending updates visible within one report interval; audit chain verifies; deleting a user/session revokes in <1 s.

## Phase 2 — Repository plane, read-only (weeks 5–9) ⟵ *the differentiator*

* `Repository` model, ecosystem adapters for `deb`/`rpm`/`apk`.
* Mirror sync: GPG-verified ingress (pinned fingerprints), content-addressed store, hardlink pools, atomic symlink publish, resumable runs, per-repo queues.
* Index generation & local re-signing (aptly for deb, createrepo_c+modifyrepo for rpm, `apk index`).
* Proxy-cache mode behind nginx for long-tail repos.
* Snapshots + retention (`keep_last_n`, `keep_days`, never-drop-pinned), manifests with per-file SHA-256.
* Host repo binding: hosts switch from upstream to `https://patchforge/repo/<slug>/` via generated bootstrap snippet (apt `.sources`, dnf `.repo`, apk line).
* UI: repositories, sync runs with live log, snapshot timeline, size/dedupe stats, retention editor.

**Exit:** a real Ubuntu + Rocky host updates **only** from the mirror with upstream egress blocked; `apt update` succeeds; upstream signature verified and local signature valid; snapshot retention thins correctly; a corrupted package is rejected and alerted, not served.

## Phase 3 — Patch orchestration (weeks 10–14)

* Planner (snapshot-pinned), policies, maintenance windows, rings, concurrency limits.
* `PatchJob` lifecycle: `pending_approval → approved → running → succeeded|failed|cancelled`, dry-run plans, freeze-on-approve.
* Approvals UI with two-person rule for production groups; auto-approve rules (security-only, CVSS threshold, age).
* Agent execution: allowlisted argv, no retries, non-interactive, streaming output, verified against plan, post-run version verification.
* Live log streaming (SSE/WebSocket), halt mid-run, ring auto-halt on failure threshold.
* Rollback job generation from previous snapshot.

**Exit:** a 3-ring rollout of a kernel update completes end-to-end; killing the agent mid-run fails the job safely and leaves the host bootable; rollback restores the previous version with a full audit trail; violating two-person rule is rejected server-side (tested via API, not just UI).

## Phase 4 — Vulnerability intelligence & compliance (weeks 15–18)

* Feeds: Ubuntu OVAL/USN, Debian Security Tracker, Red Hat CSAF/OVAL, SUSE, Alpine secdb; NVD + EPSS enrichment; VEX import for false-positive suppression.
* Cross-distro CVE view: affected hosts, fix availability in *our* snapshots, age of exposure.
* Compliance engine: policy → control mapping (ISO/IEC 27001:2022 A.8.8/A.8.32, NIST CSF 2.0 ID.RA-01/PR.PS-02, ITSG-33 SI-2/RA-5, IEC 62443-2-1 for OT zones).
* Report packs (PDF/CSV/JSON) with evidence links (job IDs, snapshot hashes, audit entries), scheduled delivery.
* SIEM export (syslog/HTTP), webhooks, chat/SMTP/ntfy notifications.

**Exit:** "show me every host exposed to CVE-x for >14 days and the patch evidence" answered in one query; a generated PDF maps each claim to a job/audit/snapshot artefact.

## Phase 5 — Air-gap & scale (weeks 19–22)

* Signed bundle export/import (packages + indexes + manifest + detached sig), atomic verification, USB/diode workflow.
* S3/MinIO content backend; multi-worker sync at scale; read replicas for reporting.
* HA story: stateless API, externalised sessions, DB failover, content store on shared storage.
* Capacity guardrails: disk quota per repo, sync throttling, bandwidth caps, backpressure.

**Exit:** a bundle built on a connected instance patches an isolated host set with zero internet and verifies byte-for-byte; sync of a 400 GB repo survives worker kill -9 and resumes.

## Phase 6 — Hardening & release (weeks 23–26)

* External pentest / targeted review (authz bypass, SSRF via upstream URL, path traversal in snapshot paths, log injection), dependency and image scanning, SBOM publication.
* Backup/restore drills, disaster recovery doc, upgrade path tests (N-1 → N), migration reversibility.
* Performance targets: 5 000 hosts reporting hourly (API p95 < 300 ms), 1 000 concurrent package downloads served from one edge node.
* Docs: operator guide, security hardening guide, API reference, runbooks, French translation for GRC deliverables.

**Exit:** pentest findings closed or accepted with rationale; restore drill RTO < 1 h, RPO < 15 min; docs sufficient for a second admin to operate without you.

## Sequencing risks & mitigations

| Risk | Mitigation |
|---|---|
| Mirror disk exhaustion | Component scoping (`main`+`security` only by default), retention defaults, quota alerts at 70/85/95 % |
| Upstream rate limits / bans | Per-repo concurrency caps, `If-Modified-Since`, mirror-selection policy, off-peak scheduling |
| Agent privilege abuse | Restricted sudoers (exact binary + args), plan allowlist, refuse any package not in the signed plan |
| Breakage from unattended patching | Rings + health gate + rollback job + reboot policy; kernel excluded from auto-approve until Phase 4 |
| Scope creep into config management | Explicit non-goal: PatchForge patches packages and serves repositories; it does not manage files/services (that is Ansible/Salt) |
