# Configuration

Configuration comes from three places, in this precedence order:

1. **Environment variables** — read once at process start (`server/app/config.py`), so changing
   one requires restarting the API
2. **Instance settings** (database, editable in **Settings → General**) — currently the instance
   name and the public base URL used by generated commands
3. **In-app objects** — groups, schedules, repositories: normal data, not configuration

Nothing is read from a config file; there is no `config.yaml` to get out of sync with the
deployment.

---

## API environment variables

### Core

| Variable | Default | Purpose |
|---|---|---|
| `PF_ENV` | `production` | `dev` relaxes a few guards (insecure cookies, verbose errors) |
| `PF_DATABASE_URL` | `sqlite:///./patchforge.db` | SQLAlchemy URL. Compose uses `postgresql+psycopg://…` |
| `PF_DB_ECHO` | `false` | log every SQL statement — debugging only, very noisy |
| `PF_SECRET_KEY` | random per process | JWT signing key. **Must be set in production**, otherwise tokens die on restart and every replica disagrees |
| `PF_ACCESS_TTL` | `900` | access-token lifetime in seconds (15 min). No refresh token exists, so this is also session length |
| `PF_REFRESH_TTL` | `604800` | reserved (refresh tokens are not implemented) |
| `PF_ENROLL_TTL` | `900` | enrolment-token lifetime (15 min), single use |
| `PF_BOOTSTRAP_ADMIN` | empty | email of the admin created on first boot |
| `PF_BOOTSTRAP_PASSWORD` | empty | password for that admin; ignored once the account exists |

### Repository plane

| Variable | Default | Purpose |
|---|---|---|
| `PF_REPO_ROOT` | `/srv/repo` | where published repositories and the cache live |
| `PF_REPO_PUBLIC_BASE` | `http://localhost:8080/repo` | base URL printed for host `sources.list` lines |
| `PF_SYNC_CONCURRENCY` | `4` | parallel upstream fetches during a mirror sync |
| `PF_KEEP_LAST_N` | `8` | snapshots to keep per repository regardless of age |
| `PF_KEEP_DAYS` | `60` | snapshot age limit |
| `PF_GPG_HOME` | `/run/secrets/gnupg` | GnuPG home for signing (mirror mode) |

### On-demand cache (`proxy-cache` mode)

| Variable | Default | Purpose |
|---|---|---|
| `PF_CACHE_MAX_BYTES` | `32212254720` (30 GiB) | **hard ceiling**; LRU eviction enforces it |
| `PF_CACHE_METADATA_TTL` | `600` | seconds a `Release`/`Packages` file is considered fresh |
| `PF_CACHE_PACKAGE_TTL` | `2592000` (30 d) | seconds a `.deb`/`.rpm` is considered fresh |
| `PF_CACHE_INACTIVE_DAYS` | `30` | evict entries unused for this long even under the ceiling |

### Policy and edge

| Variable | Default | Purpose |
|---|---|---|
| `PF_TWO_PERSON_RULE` | `true` | global switch for the approval gate; the **per-group** flag decides where it applies |
| `PF_CORS_ORIGINS` | empty | comma-separated allowed origins. Compose sets it to `PF_PUBLIC_URL` |

---

## Compose-level variables (`.env`)

These are consumed by `docker-compose.yml`, not by the application:

| Variable | Required | Notes |
|---|---|---|
| `POSTGRES_PASSWORD` | yes | Compose refuses to start without it |
| `PF_SECRET_KEY` | yes | `openssl rand -hex 48` |
| `PF_BOOTSTRAP_PASSWORD` | yes | change it in the console after signing in |
| `PF_BOOTSTRAP_ADMIN` | no | defaults to `admin@patchforge.local` — change it (reserved TLDs are rejected by the login form) |
| `PF_PUBLIC_URL` | yes | absolute URL hosts use; also becomes `PF_REPO_PUBLIC_BASE` + CORS origin |
| `PF_HTTP_PORT` | no | host port for the edge, default `8080` |

---

## Agent environment variables

Set on the **managed host** (the systemd unit sets them for you; override in
`/etc/systemd/system/patchforge-agent.service` then `systemctl daemon-reload`):

| Variable | Default | Purpose |
|---|---|---|
| `PF_SERVER` | — (required) | base URL of the PatchForge API, e.g. `https://patchforge.example.com` |
| `PF_STATE` | `/var/lib/patchforge/agent.json` | where the agent keeps its host id + API key (`0600`) |
| `PF_INTERVAL` | `3600` | seconds between inventory reports |
| `PF_POLL` | `60` | seconds between job polls — also how fast a manual refresh is picked up |
| `PF_METADATA_INTERVAL` | `21600` | seconds between automatic `apt-get update`/`dnf makecache` passes; `0` disables |
| `PF_AGENT` | `/usr/local/lib/patchforge/agent.py` | installed agent path (used by `update-agent.sh`) |

---

## Volumes and paths

| Path (container) | Compose volume | Contents |
|---|---|---|
| `/var/lib/postgresql/data` | `pgdata` | database |
| `/srv/repo` | `repo` | published repositories **and** the cache (`_cache/<slug>`) |
| `/run/secrets/gnupg` | `gpg` | signing keys for mirror mode |

Native install equivalents: `server/pf.db`, `data/repo/`, `.dev-secret`.

Back up the first two and the `.env`; the GPG volume only if you use mirror mode.

---

## Sizing the cache

The cache stores only what the fleet actually installs:

```
cache size   ≈ (packages installed across the fleet) × (average package size)
             + indexes (one per suite per architecture, tens of MB)
```

A 20-host Ubuntu fleet typically lands between 2 and 20 GB. Set
`PF_CACHE_MAX_BYTES` above that with headroom; eviction is LRU by access time, so overshooting
costs you a refetch, not a failure.

Check current usage:

```bash
du -sh /srv/repo/_cache/*                 # inside the api container
curl -fsS -H "Authorization: Bearer $TOKEN" http://localhost/api/v1/repositories | jq '.[].cache'
```

The console shows the same numbers on each repository card, plus hits/misses and *upstream
traffic avoided* since the last restart.

---

## Time zone — read this before creating schedules

Cron expressions are evaluated in the **server's local time**, which is what an operator means
by "2 AM". Two consequences:

- Containers inherit UTC unless you set `TZ`. If your fleet lives in one zone, set
  `TZ=America/Edmonton` (or yours) on the `api` service so schedules match expectations.
- A schedule whose window falls inside a maintenance shutdown simply never fires. Put windows
  inside the hours the server is actually up.

---

## Instance settings (in the console)

**Settings → General**:

| Setting | Effect |
|---|---|
| Instance name | label in the console |
| Public base URL | what generated install commands and repository URLs point at; empty means "follow the console's origin" |

It must be an absolute `http(s)://` URL — a bare host is rejected with 422 because it would
produce commands that fail on the host rather than here. Changing it does **not** move the
service: update DNS/nginx to match, then reissue enrolment commands.

---

## Applying changes

```bash
# Compose
docker compose up -d            # recreates the api container with new env values
docker compose logs -f api | head -20

# Native
bash scripts/restart.sh
```

Config is read at start: nothing picks up an environment change without a restart, and that is
intentional — a half-applied configuration is worse than a stale one.

## Upstream TLS (vendor repositories)

A `proxy-cache` repository that points at an https upstream is fetched by the API, so the
container must trust that certificate. On the lab network the firewall intercepts TLS and the
vendor chain is unknown:

| `PF_UPSTREAM_CA_BUNDLE` | *(empty)* | PEM bundle holding the CA of a TLS-inspecting firewall. Needed when caching an **https** vendor repository (download.docker.com, packages.wazuh.com) on a network that intercepts TLS |
| `PF_UPSTREAM_INSECURE` | `false` | Disable upstream certificate verification. Last resort: content integrity still comes from apt's GPG check on the host, but never use it on a network you do not control |

Check the failure in the API log: `upstream fetch failed: [SSL: CERTIFICATE_VERIFY_FAILED]`.
Prefer the bundle — export the interception CA from Sophos, mount it into the container, and set
`PF_UPSTREAM_CA_BUNDLE` to that path. `PF_UPSTREAM_INSECURE=true` unblocks a demo but hides a real
man-in-the-middle, which is exactly what PKI exists to catch.

## Delivery channels (tools and agent)

| Variable | Default | Purpose |
|---|---|---|
| `PF_PUBLIC_URL` | *(from `/etc/patchforge/tools.env`)* | base URL of the server; the host scripts refuse to guess it |
| `PF_TOOLS_BASE` | `<PF_PUBLIC_URL>/tools` | directory serving `point-host-at-repo`, `check-host-repo`, `rollout-host` — point it at GitHub raw to deliver from the repository |
| `PF_AGENT_URL` | *(derived)* | full URL of `patchforge-agent.py`; wins over the two below |
| `PF_AGENT_BASE` | `<PF_SERVER>/agent` | directory holding the agent, e.g. GitHub raw |

`rollout-host` writes `/etc/patchforge/tools.env` (0644) with `PF_PUBLIC_URL` and
`PF_TOOLS_BASE` on first install, so later invocations need no environment. Delete that file
to force explicit configuration again.
