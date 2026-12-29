# PatchMon — Technical Analysis (reference study)

*Research date: 2026-12-27. Sources: github.com/PatchMon/PatchMon, patchmon.net, patchmon.net/docs, DeepWiki code walkthroughs, public issue tracker.*

## 1. What PatchMon is

A centralised Linux/FreeBSD/Windows patch **monitoring and orchestration** platform. Licence **AGPL-3.0**, ~3.8k stars, created Sept 2025, 27+ releases — a mature product by 2026 standards, not a prototype.

| Layer | Technology |
|---|---|
| Server | Go 1.26, `chi` router, `sqlc` generated queries, single static binary |
| Frontend | React + Vite, **compiled and embedded** into the server binary (`embed.FS`) |
| Database | PostgreSQL 17, migrations run automatically at startup |
| Queue / cache | Redis 7 via **Asynq** |
| Agent | Go binary, 10 platform variants (linux/freebsd/windows × amd64/386/arm64/arm) |
| Sidecar | `guacd` (Apache Guacamole) for in-browser RDP |
| Deploy | Docker Compose (server + postgres + redis + guacd), Proxmox LXC script, managed Cloud |

### Communication model

* Agents are **outbound-only**: they dial the server, never the reverse. No inbound firewall rules, no SSH/WinRM exposure.
* Two channels: HTTPS for reports and commands, and a **persistent WebSocket** (`/api/v1/agents/ws`) for real-time events, live patch log streaming, Docker event push, and the SSH/RDP proxy tunnels.
* Reports are timer-driven with a **deterministic stagger** (offset derived from the agent API ID) to avoid thundering herd. Server can push config changes (interval, integrations) over the socket.
* Agent self-update with SHA-256 verification of the downloaded binary.

### Functional surface

**Patching:** dry-run validation that captures the exact transaction plan → one-click approval → execution with per-host audit trail; scheduled policies (immediate / maintenance window / delayed rollout); live stdout/stderr streaming over WebSocket with mid-run stop; selective patching (named packages, security-only, full upgrade); full run history.

**Visibility:** host inventory (OS, kernel, uptime, last check-in), fleet-wide package inventory with up-to-date / update-available / security-update badges, package version history, **repository inventory** (what repos each host is configured with), Docker containers/images/volumes/networks with digest drift.

**Security & compliance:** OpenSCAP CIS benchmarks + Docker Bench, per-rule results, score history, remediation guidance, SSG datastream management; alerting (host-down, pending updates, agent out of date) routed to Slack/Discord/email/ntfy/webhook with assignment and resolution tracking; RBAC with custom roles and granular permissions; OIDC/SSO with group→role mapping; TOTP 2FA; session management.

**Ops:** browser SSH (direct or **proxied through the agent**, so no inbound SSH), browser RDP, AI terminal assistant, 33+ integrations (Proxmox auto-enrolment, Ansible, Homepage…), REST `/api/v1` with JWT + Swagger at `/api-docs`.

### Package-manager coverage

`apt` (Debian/Ubuntu), `dnf`/`yum` (RHEL family), `apk` (Alpine), `pacman` (Arch), `zypper` (SLES/openSUSE), FreeBSD `pkg` + `freebsd-update`, Windows Update + winget.

Security classification is derived **from the package manager's own metadata**: apt origin strings containing `security` (with a deliberate guard against packages merely *named* "security"), `dnf updateinfo list security` advisory IDs, and `pkg audit -F` on FreeBSD. There is no independent CVE vulnerability database (OVAL/CSAF/NVD) — "vulnerable" means "the distro marks this update as security-relevant".

## 2. Strengths worth preserving

1. **Outbound-only agent + zero inbound ports.** The single best architectural decision: it works through NAT, avoids firewall change tickets, and removes a listening service from every managed host.
2. **Dry-run → approve → execute.** Separating *plan* from *apply* is what makes unattended patching auditable. Approver, timestamp, package set and exit code are all recorded.
3. **One binary, no runtime at deploy time.** Frontend embedded, migrations automatic — the operational simplicity explains much of its adoption.
4. **Live streaming of patch output.** Turns a black-box automation into something an operator will actually trust.
5. **Metadata-driven security flagging across 7 package managers.** Pragmatic: no CVE feed plumbing, yet usable prioritisation.
6. **Two-person-safe defaults.** Approval is a first-class entity, not a checkbox buried in a cron entry.
7. **Documentation discipline** (195/235/139-page guides) and a real release cadence.

## 3. Limitations and gaps (the design space)

Ordered by how much they matter for a hardening-focused deployment.

### 3.1 No repository hosting, mirroring or caching — the big one

PatchMon **inventories** repositories (parses `sources.list`, `.repo`, `apk/repositories`, `pacman.conf`) and shows which hosts use which URL, plus an HTTPS-vs-HTTP "security score". It does **not** host, mirror, snapshot or cache a single byte of package content. Every host still pulls from the public internet, independently.

Consequences:

* **N hosts × M MB per update** of upstream egress; no bandwidth reduction, no offline operation.
* **No supply-chain control.** Hosts trust whatever the upstream mirror serves at the moment of the run.
* **No reproducibility.** "What exactly was on the mirror when we patched this host in March?" is unanswerable.
* **Upstream drift breaks runs.** Issue #1271 documents Alpine runs failing with *"package mentioned in index not found"* because the mirror changed between `apk update` and `apk upgrade` — the plan and the repository were not the same object.
* **Tamper risk is delegated to the distro.** Advisory CVE-2026-109518 (apt retry logic letting an on-path attacker swap a package during a retried HTTP download) had to be mitigated in the agent by disabling acquire retries. With a locally verified mirror, that class of risk is structurally removed.
* Air-gapped operation is claimed at the marketing level ("support for isolated environments") but the mechanics are missing: agents need outbound 443, and there is no way to carry a vetted patch set across an air gap.

### 3.2 No snapshot / pinning / rollback

Plans reference package **names and versions**, but nothing anchors them to an immutable repository state. There is no "patch to snapshot 2026-12-01" primitive and no downgrade/rollback path if a patch run breaks a service. For change management (§ ISO 27001 A.8.32) and post-incident recovery, this is the missing half of the story.

### 3.3 No staged/ring rollout with automatic halt

Policies target host groups; there is no canary → wave → fleet progression with health gates and **automatic stop on failure-rate threshold**. A bad kernel lands everywhere at once.

### 3.4 CVE data is distro-flag-derived only

No OVAL, CSAF/VEX, NVD or EPSS ingestion, so: no cross-distro CVE view, no "which of my hosts are affected by CVE-2026-XXXX", no risk ranking, no false-positive suppression via VEX. Security flagging is only as good as the mirror's metadata.

### 3.5 Reporting is product-shaped, not framework-shaped

Reports show patch activity and CIS scores; they are not mapped to control frameworks (ISO 27001 Annex A, NIST CSF 2.0, ITSG-33, IEC 62443). An auditor asking "evidence that critical patches were applied within 14 days for these 40 assets" requires manual assembly.

### 3.6 Architectural constraints

* **Single binary + local filesystem** state means horizontal scale-out is effectively "bigger box"; repo content work (the heavy I/O) has nowhere to run except the one process.
* **Redis/Asynq coupling** is fine but adds a second stateful dependency for what is mostly scheduled work.
* **Monolithic embedded UI** — no plugin surface; extending the UI means forking under AGPL.
* **Custom permission strings** are flexible but drift between UI and API; no policy-as-code export.
* **No Terraform/Ansible-native desired-state model** — the API is imperative (trigger a run), not declarative (this host must be at this baseline).

## 4. Licensing note (important)

AGPL-3.0 is strong copyleft with a **network clause (§13)**: if you run a modified version as a network service, you must offer the corresponding source to users of that service. Building an **independent implementation from public documentation and observed behaviour** carries no obligation — features and architecture ideas are not copyrightable, code is. Rules for this project:

* No PatchMon source, SQL, React components or agent code is copied, transcribed or "cleaned up".
* No PatchMon assets, logos, screenshots or doc text are reused.
* Reference behaviour only; independent data model, independent code, permissive licence (Apache-2.0 recommended) so it can be embedded in commercial and air-gapped client environments.
* If any PatchMon snippet were ever desired, it would have to be AGPL-licensed and the whole derived work AGPL — avoided deliberately.

## 5. What the reference tells us to build

Keep: outbound-only agent, plan/approve/apply separation, live run streaming, fleet package+repo inventory, dry-run, RBAC/OIDC, alerting, API-first.

Add (differentiators):

1. **Integrated package repository platform** — mirror, snapshot, verify, re-sign, serve, retain (this is the requirement's core and PatchMon's biggest gap).
2. **Snapshot-pinned patching** — a patch job references an immutable snapshot ID; the plan is validated against that snapshot's manifest, so drift cannot happen and "what we shipped" is provable.
3. **Rollback as a first-class operation** — earlier snapshot + downgrade plan, with the same approval trail.
4. **Ring-based rollout with health gates and auto-halt.**
5. **Real vulnerability intelligence** — OVAL/CSAF/VEX/NVD + EPSS, cross-distro CVE view.
6. **Framework-mapped compliance evidence** — ISO 27001 / NIST CSF 2.0 / ITSG-33 / IEC 62443 report packs.
7. **Air-gap bundle workflow** — signed, exportable patch sets with import verification.
8. **Hash-chained audit log** — tamper-evident evidence, exportable for auditors.
