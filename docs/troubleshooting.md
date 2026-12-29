# Troubleshooting

## Where the logs are

| Deployment | Component | Command |
|---|---|---|
| Compose | API | `docker compose logs -f api` |
| Compose | edge | `docker compose logs -f edge` |
| Compose | database | `docker compose logs -f database` |
| Native | API | `journalctl -u patchforge-api -f` (or `/tmp/pf.log` when started by `dev-run.sh`) |
| Managed host | agent | `journalctl -u patchforge-agent -f` |
| Managed host, no systemd | agent | `/var/log/patchforge-agent.log` |

The **audit trail in the console** is the first place to look for "who changed what": it records
the actor, the HTTP path and a before/after diff for every mutation.

---

## Fast triage

```bash
# 1. is the API alive, and at which version?
curl -fsS http://127.0.0.1:8080/api/v1/healthz

# 2. does the whole contract work? (login, permissions, hosts, jobs, audit, verify)
python3 scripts/selftest.py <hostname>              # runs on the PatchForge server
PF_PASSWORD='…' python3 scripts/selftest.py <hostname>

# 3. environment sanity: python, deps, paths, ports, permissions
bash scripts/doctor.sh

# 4. end-to-end API walk (leaves nothing behind)
bash scripts/smoke-test.sh

# 5. is the audit chain intact?
curl -fsS -H "Authorization: Bearer $TOKEN" http://127.0.0.1:8080/api/v1/audit/verify
```

---

## Symptom → cause → fix

### The console says "session expired" after a while

Access tokens last `PF_ACCESS_TTL` (15 minutes) and there is **no refresh token** — this is a
known limitation, not a bug. Sign in again. If it is disruptive, raise `PF_ACCESS_TTL` and
restart; that widens the window rather than fixing the design.

### `403 missing permission: … — signed in as <role>`

The account you are using lacks that permission. Common case: the console was opened as
`approver`, which may approve but not create repositories (`repo:write`). The UI disables those
buttons with a tooltip; the API returns the same refusal. Sign in as an account that holds it.

### A host shows **awaiting report** forever

The agent never checked in.

```bash
systemctl status patchforge-agent --no-pager
journalctl -u patchforge-agent -n 50 --no-pager
python3 /usr/local/lib/patchforge/agent.py report      # proves auth + connectivity
```

`report` returning 401/403 means the key is stale → re-enrol. Nothing at all means the service
is not running or cannot reach `PF_SERVER` (DNS, TLS, firewall).

### A run is stuck in `running` with an empty live log

Two possibilities, and the platform no longer leaves you guessing: a run with no agent activity
for **15 minutes** is failed automatically with an actionable reason.

```bash
# on the host
journalctl -u patchforge-agent -n 100 --no-pager
ps -eo pid,etime,stat,cmd | grep -E "apt|dpkg" | grep -v grep
systemctl list-units 'pfjob-*' --all --no-pager     # the transient transaction unit
fuser -v /var/lib/dpkg/lock-frontend                # who holds the lock
```

| Finding | Fix |
|---|---|
| a `pfjob-*` unit active, apt alive but silent | apt is waiting on a lock or a prompt: `systemctl stop 'pfjob-*'`, then `dpkg --configure -a` |
| no apt process, agent `active` | the result POST failed — the log shows the HTTP error; cancel the job |
| agent `failed`/restarting | the journal has the traceback |

If the agent is alive and finishes late, its real result **overrides** the watchdog verdict.

### "Refresh inventory" does not change the update count

Inventory is built from `apt-get -s upgrade`, i.e. from the host's package **metadata**. A
refresh makes the agent run `apt-get update` first *only from agent 0.2.4 onwards*; an older
agent just re-reads the same stale index.

```bash
grep AGENT_VERSION /usr/local/lib/patchforge/agent.py   # must be 0.2.4+
```

Also check the audit trail for `host.inventory_refreshed` — it records how long the request
waited, so "clicked and nothing happened" is visible.

### The cache stays empty / hosts still download from the internet

Almost always a source-selection problem, not a proxy problem. See
[user-guide.md#repository-plane](user-guide.md#repository-plane). Checklist:

```bash
# on the host: is PatchForge the only source?
grep -r "http" /etc/apt/sources.list /etc/apt/sources.list.d/ | grep -v 192.168.1.20

# was the package actually fetched, or served from apt's own archive cache?
apt-get clean
apt-get -o Dir::Etc::sourcelist=/etc/apt/sources.list.d/00-patchforge.list \
        -o Dir::Etc::sourceparts=/dev/null install --reinstall -y <package>
```

Two traps that look identical from the outside:

- `Need to get 0 B` — apt answered from `/var/cache/apt/archives`; run `apt-get clean` first.
- `Pin: origin` decides the **version**, not the **source**. With equal versions apt downloads
  from whichever source loads first, and `sources.list` loads before `sources.list.d/`. A pin
  showing priority 1001 in `apt-cache policy` proves nothing about where bytes came from.

A file in `/etc/apt/preferences.d/` with a dot in its name (`patchforge.pref`) is **silently
ignored** — the directory accepts only alphanumerics, `-` and `_`.

### Rollback fails with "no longer offered by any configured repository"

Correct behaviour: upstream drops superseded builds, so the older `.deb` is gone. Durable
rollback needs a retained package pool or a mirror snapshot. Until then, roll back promptly, and
put the host **on hold** afterwards so the next schedule does not re-apply the patches.

### A run fails with `exit 6` / "package database is dirty"

`dpkg --audit` reports half-installed packages — typically dpkg was killed mid-unpack.

```bash
dpkg --audit
dpkg --configure -a
apt-get -f install
```

Then refresh inventory; the **needs repair** badge clears once the agent's next report shows a
clean database.

### `SSL certificate verify failed` talking to an upstream mirror

Something on the path is intercepting TLS (a UTM/firewall doing SSL inspection) and presenting
its own certificate. Options: import that CA into the container/host trust store, allow-list the
service, or use a PatchForge `proxy-cache` repository — the cache relays bytes and apt verifies
Ubuntu's GPG signature on the client, so interception does not break it.

### Port already in use

```bash
ss -ltnp | grep -E ':(8080|8000|8099)'
```

Change `PF_HTTP_PORT` in `.env` and `docker compose up -d`.

### API exits immediately / restarts in a loop

```bash
docker compose logs --tail=80 api
```

| Message | Cause |
|---|---|
| `PF_SECRET_KEY` unset | Compose refuses by design; set it in `.env` |
| `password authentication failed` | `POSTGRES_PASSWORD` changed but the `pgdata` volume still holds the old one — restore the password or recreate the volume (destroys data) |
| `Address already in use` | another process on 8000 inside the network namespace |
| traceback at import | a broken build: native installs run `bash scripts/restart.sh` which does an import check first |

### `database is locked` (SQLite)

SQLite with several API workers or a long-running write collides. Either run one worker, or move
to Postgres (`PF_DATABASE_URL=postgresql+psycopg://…`), which the Compose stack does by default.

### Login rejects the bootstrap email with 422

The login form validates the address; reserved TLDs (`.local`, `.test`, `.internal`,
`.example`) are rejected by the email validator. Use a real-looking domain such as
`admin@patchforge.example.com`.

### Enrollment command fails with `curl: (23) Failure writing output`

The target directory does not exist — usually because the command was run on the PatchForge
server, which has no agent. `install.sh` creates it; running it on a managed host is the fix.
`update-agent.sh` detects this and exits 2 with an explicit message.

### A job stays `approved` and the host never starts it

The agent is not polling (dead, or an old version crashed on the response shape). Check
`journalctl -u patchforge-agent`. Agents older than 0.2.0 are served a legacy job list by
design; anything else means the process is not running.

---

## Collecting evidence for a bug report

```bash
{ curl -sS http://127.0.0.1:8080/api/v1/healthz; echo
  docker compose ps
  docker compose logs --tail=200 api
  python3 scripts/selftest.py "$(hostname)"
} > /tmp/patchforge-diag-$(date +%F).txt
```

Scrub hostnames, IPs and tokens before attaching it to a public issue.
