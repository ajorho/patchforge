# PatchForge

Centralised Linux patch management **with a package repository plane**. PatchMon tells you
what is missing on each host; PatchForge also controls **where the packages come from**, so a
fleet can be patched from a local cache or mirror instead of pulling the same bytes from
Canonical's mirrors on every machine.

Two planes, one service:

- **Patch plane** — an outbound-only agent reports inventory, the server plans against a
  snapshot, an approver signs off, the agent runs the transaction and streams the log back.
- **Repository plane** — `proxy-cache` (fetch on demand, LRU-evicted, hard disk ceiling) and
  `mirror` (full snapshot, offline-capable) both served from `/repo/<slug>/`, so switching
  modes never changes a host's `sources.list`.

## Why this exists

| Problem with agentless/agent patch tools | How PatchForge answers it |
|---|---|
| Every host downloads the same packages from the internet | One cache or mirror on the LAN; hosts patch with no internet dependency |
| "Patch everything now" with no review | Plans are materialised, frozen, and approved before anything runs; security-only first runs |
| A bad patch cannot be undone | Rollback is a first-class job that reinstalls the exact versions the run replaced |
| Nobody can prove who changed what | Append-only, hash-chained audit trail; `GET /api/v1/audit/verify` names the first tampered entry |
| A hung agent leaves a job "running" forever | A watchdog fails silent runs after 15 minutes with an actionable reason |

## Architecture

```
                        ┌──────────────────────────────────────────┐
   operator ─────────►  │  console (single-file HTML, served by API)│
                        └──────────────────┬───────────────────────┘
                                           │ HTTPS
                        ┌──────────────────▼───────────────────────┐
                        │  nginx edge  ──►  FastAPI  ──►  Postgres  │
                        │     │                │                    │
                        │     └── /repo/ ──────┤  proxy-cache /     │
                        │         (apt client) │  mirror + pool     │
                        └──────────────────▲───┴────────────────────┘
                                           │ agent polls outbound (60 s)
                  ┌────────────────────────┼────────────────────────┐
              ┌───┴────┐              ┌────┴───┐               ┌─────┴──┐
              │ host A │              │ host B │               │ host C │
              └────────┘              └────────┘               └────────┘
```

Agents never accept inbound connections and hold no credentials for other hosts: each one
carries a single API key for itself.

## Feature set

- Inventory for deb / rpm / apk hosts (installed + available + security flag)
- Snapshot-pinned plans; `.deb`/`.rpm` version comparison, not string comparison
- Approval workflow with a per-group two-person rule
- Scheduled patching (cron, maintenance windows, reboot policy, run-now)
- Live streaming log per run, cancel, and rollback to the previous versions
- Host hold: freeze one host so plans and schedules skip it
- Package cache with hard ceiling, LRU eviction, hit/miss counters and bandwidth saved
- Host groups, enrolment tokens (single-use, 15 minutes), agent re-enrolment
- RBAC (viewer / operator / approver / admin), instance settings, self-service passwords
- Hash-chained audit trail with filters, CSV export and chain verification
- Additive schema migration at startup, so upgrades do not require downtime rituals

## Quickstart (Docker Compose)

```bash
git clone https://github.com/<you>/patchforge.git && cd patchforge

cat > .env <<EOF
POSTGRES_PASSWORD=$(openssl rand -hex 24)
PF_SECRET_KEY=$(openssl rand -hex 48)
PF_BOOTSTRAP_ADMIN=admin@patchforge.example.com
PF_BOOTSTRAP_PASSWORD=$(openssl rand -base64 18)
PF_PUBLIC_URL=http://localhost:8080
PF_HTTP_PORT=8080
EOF
chmod 600 .env

docker compose up -d --build
curl -fsS http://localhost:8080/api/v1/healthz
```

Open `http://localhost:8080`, sign in with the bootstrap admin, **change the password
immediately**, then add a host and run the install command the console gives you.

Full steps: [docs/installation.md](docs/installation.md).

## Documentation

| Document | Covers |
|---|---|
| [installation.md](docs/installation.md) | Prerequisites, Docker/Compose deployment, first host, hardening checklist |
| [configuration.md](docs/configuration.md) | Every environment variable, volumes, cache sizing, retention, timezone |
| [user-guide.md](docs/user-guide.md) | Console walkthrough: hosts, plans, approvals, schedules, repositories, audit |
| [agents.md](docs/agents.md) | Agent install, enrolment, status/start/stop/restart, connectivity, exit codes |
| [versioning.md](docs/versioning.md) | Version discovery, upgrade paths, rollback, compatibility |
| [troubleshooting.md](docs/troubleshooting.md) | Symptom → diagnostic → fix, log locations |
| [maintenance.md](docs/maintenance.md) | Backup/restore, monitoring, retention, routine schedule |
| [architecture.md](docs/02-architecture.md) | Components, data model, trust boundaries |
| [patchmon-analysis.md](docs/01-patchmon-analysis.md) | Functional comparison that drove the design |
| [roadmap.md](docs/03-roadmap.md) | Phases and exit criteria |
| [TESTING.md](TESTING.md) | Four test tiers: logic, API smoke, host loop, scale |
| [PUBLISHING.md](PUBLISHING.md) | Step-by-step guide to publishing this repository on GitHub |

## Repository layout

```
server/            FastAPI application (models, api, services: planner, mirror, scheduler)
agent/             single-file stdlib Python agent (outbound only)
ui/                console: one HTML file, no build step
deploy/            install.sh, update-agent.sh, nginx edge config
scripts/           operator tools: restart, selftest, smoke-test, doctor, reissue-token,
                   setup-cache-repo, rollback-selftest
docs/              documentation (start with installation.md)
```

## Status and honest limitations

Working and exercised on real hosts: planning, approval, execution with live log, rollback,
holds, schedules, cache (indexes **and** payloads, both directions), audit trail, RBAC.

Known gaps, in the order they matter:

- **`mirror` mode is unproven end to end** — the code path exists (aptly-based) but has not
  produced a verified snapshot; `proxy-cache` is what runs in the reference deployment.
- **A rollback only works while the older build is still offered** by a configured
  repository. Superseded builds are dropped upstream, so rollback needs either a snapshot
  or a retained package pool (planned).
- **No refresh tokens**: access tokens last `PF_ACCESS_TTL` (15 min) and there is no silent
  renewal, so a console session ends after that; a password reset does not revoke sessions
  already issued.
- **Single node**: the API assumes one writer (SQLite default, Postgres supported but multiple
  API replicas are untested). `role_bindings` is not enforced — permissions are global per role.
- **rpm/apk hosts** are implemented but only deb has been used in anger.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md). Security reports: [SECURITY.md](SECURITY.md).

## License

Apache-2.0. See [LICENSE](LICENSE).
