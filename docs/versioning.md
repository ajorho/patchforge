# Version management

## What has a version

| Component | Where the version lives | How to read it |
|---|---|---|
| **API** | `server/app/version.py` (`API_VERSION`) | `curl -fsS https://patchforge.example.com/api/v1/healthz` → `{"version":"0.1.0"}` |
| **Console** | none — it ships with the API | it is served by the same process, so it is always the matching build |
| **Agent** | `AGENT_VERSION` in `agent/patchforge-agent.py` | `python3 /usr/local/lib/patchforge/agent.py --version`, or the host drawer in the console |
| **Container image** | image tag / build | `docker compose images`, or `docker inspect --format '{{.Created}}'` |

Current line: **API 0.1.0**, **agent 0.2.4**. The two numbers move independently: the agent is
redeployed to hosts, the API to the server.

---

## Compatibility

| API | Agent | Result |
|---|---|---|
| 0.1.x | 0.2.x | fully supported |
| 0.1.x | 0.1.x | supported: the server detects the old `patchforge-agent/0.1` user agent and answers with the legacy job list shape |
| 0.1.x | 0.3+ | unsupported (future) |
| 0.2+ | 0.2.x | unsupported — upgrade the agent first, then the API |

Rule of thumb: **upgrade agents after the API**, never before. An old agent is handled by the
shim; a new agent talking to an old API is not.

---

## Upgrading the API

### Compose

```bash
cd /path/to/patchforge
git fetch --tags && git checkout v0.2.0        # or: git pull
docker compose build api
docker compose up -d                           # recreates only what changed
docker compose ps
curl -fsS http://localhost:8080/api/v1/healthz # version must match the tag
```

Additive schema changes are applied automatically at startup (`sync_schema`): missing columns
are added, existing data is preserved, and a line is logged:

```bash
docker compose logs api | grep "schema: added"
```

There is no separate migration step and no downtime beyond the container restart. This covers
**additive** changes only — drops, renames and backfills would need a real migration tool, and
a release that does one will say so in its notes.

### Native

```bash
cd /opt/patchforge
git fetch --tags && git checkout v0.2.0
server/.venv/bin/pip install -r server/requirements.txt
bash scripts/restart.sh
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8099/api/v1/healthz
```

`restart.sh` performs an import check before serving, so a broken release fails loudly at
restart instead of half-booting.

---

## Upgrading agents

```bash
# one host
curl -fsS https://patchforge.example.com/update-agent.sh | \
  PF_SERVER=https://patchforge.example.com bash
grep AGENT_VERSION /usr/local/lib/patchforge/agent.py
```

The updater keeps the existing API key (no re-enrolment), validates the download, restarts the
unit and verifies it came back `active`. Roll it out to one host first, confirm the console
shows the new `agent_version` and a fresh report, then to the fleet.

---

## Rolling back

### Code

```bash
git checkout v0.1.0
docker compose build api && docker compose up -d     # or: bash scripts/restart.sh
```

Because schema changes are additive, a downgrade leaves the newer columns in place and the old
code ignores them — normally enough. If a release performed a destructive change (none so far),
restore the database backup taken before the upgrade.

### Agent

Agents are a single file; keep the previous one:

```bash
cp /usr/local/lib/patchforge/agent.py /usr/local/lib/patchforge/agent.py.bak-$(date +%F)
# roll back
install -m 0755 /usr/local/lib/patchforge/agent.py.bak-2026-01-15 /usr/local/lib/patchforge/agent.py
systemctl restart patchforge-agent
```

### Repository cache / database

Code rollback never touches `/srv/repo` or the database. Restoring either is a separate,
deliberate operation — see [maintenance.md](maintenance.md).

---

## Release checklist (maintainers)

1. bump `server/app/version.py` and, if the agent changed, `AGENT_VERSION`
2. update `CHANGELOG.md` with Added / Changed / Fixed / Known limitations
3. run the test suite: `cd server && .venv/bin/python -m pytest tests -q`
4. smoke the console by hand: plan → approve → run → live log → rollback
5. tag: `git tag -a v0.2.0 -m "v0.2.0" && git push --tags`
6. upgrade one host and one agent before the fleet
