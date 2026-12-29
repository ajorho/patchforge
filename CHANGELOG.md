# Changelog

All notable changes to this project. The API and the agent are versioned separately; both
numbers are listed when either moves.

## 0.1.0 — initial release (API 0.1.0, agent 0.2.4)

### Added

**Patch plane**
- Host inventory for deb / rpm / apk with installed and available versions and a security flag
- Snapshot-pinned, materialised plans — what is approved is what runs
- Approval workflow with a per-group two-person rule; rejection cancels the job
- Live streaming run log, cancel, and rollback to the exact previous versions
- Host hold: freezes patching for one host, honoured by every planning path
- Cron schedules with maintenance windows, reboot policy, security-only mode and run-now
- Watchdog: a run silent for 15 minutes is failed with an actionable reason; a late agent
  result still overrides the verdict
- Host groups, single-use enrolment tokens, agent re-enrolment, inventory refresh on demand

**Repository plane**
- `proxy-cache` repositories: fetch on demand, LRU eviction against a hard byte ceiling,
  hit/miss counters and "upstream traffic avoided"
- `mirror` repositories (aptly-based) — implemented, not yet proven end to end
- Per-repository sync runs, snapshot retention, cache purge, safe delete (files are never
  removed from disk with the definition)

**Platform**
- Console: single-file HTML, no build step, teal dark theme, 12-column fluid grid
- RBAC: viewer / operator / approver / admin, enforced server-side and mirrored in the UI
- Hash-chained audit trail with filters, per-entry detail, CSV export and chain verification
- Instance settings (name, public base URL), self-service passwords, admin password reset
- Additive schema migration at startup, so upgrades need no manual step
- Operator tooling: `restart.sh`, `selftest.py`, `smoke-test.sh`, `doctor.sh`,
  `reissue-token.py`, `setup-cache-repo.py`, `rollback-selftest.py`, `update-agent.sh`

### Known limitations

- `mirror` mode has not produced a verified snapshot; `proxy-cache` is the proven path
- Rollback works only while the older build is still offered by a configured repository —
  a retained package pool is planned
- No refresh tokens: sessions end after `PF_ACCESS_TTL` (15 min), and a password reset does not
  revoke sessions already issued
- Single writer assumed; multiple API replicas are untested
- rpm and apk hosts are implemented but have only been exercised as deb
