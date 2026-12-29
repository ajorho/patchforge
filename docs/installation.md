# Installation

Two supported shapes:

| Shape | Use it for | Section |
|---|---|---|
| **Docker Compose** | Anything you would call production | [Compose install](#compose-install) |
| **Native (systemd) on one Linux host** | A lab, a laptop, or when you want the source tree live | [Native install](#native-install) |

Both run the same application; only the packaging differs.

---

## What gets deployed

| Service | Image / path | Port | Role |
|---|---|---|---|
| `database` | `postgres:17-alpine` | internal | state, audit trail |
| `api` | built from `server/Dockerfile` | 8000 internal | FastAPI + scheduler + console |
| `edge` | `nginx:1.27-alpine` | `${PF_HTTP_PORT}` (default 8080) | TLS termination point; proxies `/repo/` to the API so both mirror and cache modes work |
| `cache` (optional) | `sameersbn/apt-cacher-ng` | internal | legacy on-demand cache; not needed when using a PatchForge repository |

The API image bundles `aptly`, `createrepo-c`, `dnf`, `rsync` and `gnupg` so one node can run
the whole stack without extra tooling.

## Prerequisites

| Item | Minimum | Notes |
|---|---|---|
| Docker Engine | 24.x with Compose v2 (`docker compose`) | `docker-compose` v1 will not work |
| CPU / RAM | 2 vCPU / 2 GB | mirror syncs are I/O bound, not CPU bound |
| Disk | 20 GB + cache | the cache defaults to a 30 GiB ceiling (`PF_CACHE_MAX_BYTES`) |
| OS | any Linux with cgroups v2 | the repo plane assumes a POSIX filesystem |
| Network | one LAN address hosts can reach | agents dial **out** to it; no inbound ports on hosts |

The reference deployment is a single LXC/VM with Docker; a Raspberry Pi class box will run it
but not with a 30 GiB cache.

---

## Compose install

### 1. Get the code

```bash
git clone https://github.com/<you>/patchforge.git
cd patchforge
```

### 2. Create `.env`

`docker-compose.yml` refuses to start without the three marked variables, which is deliberate:
a stack that boots with a default admin password is a stack that ships with one.

```bash
cat > .env <<EOF
POSTGRES_PASSWORD=$(openssl rand -hex 24)
PF_SECRET_KEY=$(openssl rand -hex 48)
PF_BOOTSTRAP_ADMIN=admin@patchforge.example.com
PF_BOOTSTRAP_PASSWORD=$(openssl rand -base64 18)
PF_PUBLIC_URL=http://192.168.1.20:8080
PF_HTTP_PORT=8080
EOF
chmod 600 .env
cat .env          # note the bootstrap password somewhere safe, then delete that note
```

`PF_PUBLIC_URL` is what the console tells hosts to use. Set it to the address your hosts can
reach, not `localhost`, unless you are only evaluating locally.

### 3. Start

```bash
docker compose up -d --build
docker compose ps
```

Expect `api` to report `healthy` within ~30 s (the image ships a healthcheck). If it restarts
in a loop, read the log first:

```bash
docker compose logs -f api
```

### 4. Verify the API

```bash
curl -fsS http://192.168.1.20:8080/api/v1/healthz
```

### 5. Sign in and change the password

Open `http://192.168.1.20:8080`, sign in as `PF_BOOTSTRAP_ADMIN`. The header **Password**
button changes it. Do this before adding hosts — the bootstrap password is in your shell
history by design.

### 6. Enrol the first host

In the console: **Hosts → Add host** → choose a group (or none) → copy the generated command
and run it as root on the target:

```bash
curl -fsSL http://192.168.1.20:8080/install.sh | \
  PF_SERVER=http://192.168.1.20:8080 PF_TOKEN=<single-use-token> bash
```

The token is single-use and expires in 15 minutes. The installer verifies/installs `python3`
and `ca-certificates`, writes the agent to `/usr/local/lib/patchforge/agent.py`, and starts
`patchforge-agent.service`.

The host appears in the console within a minute with its package inventory. Full agent detail:
[agents.md](agents.md).

### 7. Create a package repository and point a host at it

This is the part that saves bandwidth. On the server:

```bash
docker compose exec api python /app/scripts/setup-cache-repo.py \
  --slug ubuntu-noble-security \
  --upstream https://security.ubuntu.com/ubuntu --dist noble-security \
  --public http://192.168.1.20:8080
```

It prints the `deb` line for the host. On the host, add it **in addition to** (not instead of)
the normal sources while you test, then switch over once the payload path is proven:

```bash
echo 'deb http://192.168.1.20:8080/repo/ubuntu-noble-security/ noble-security main universe' \
  > /etc/apt/sources.list.d/00-patchforge.list
apt-get clean && apt-get update
```

To cut a host over completely (no internet dependency for patching), move the distribution's
own sources aside — see [user-guide.md](user-guide.md#repository-plane).

### 8. Prove the loop

**Hosts → Plan patch → Approve → Patches → Live log.** A successful run ends `succeeded` with
the transaction output; the host's *Updates* count drops.

---

## TLS

The bundled `edge` service serves plain HTTP. For anything beyond a lab, put TLS in front —
either terminate on this nginx (mount certs and add a `listen 443 ssl` server block in
`deploy/nginx/edge.conf`) or front it with an existing reverse proxy. Then:

1. set `PF_PUBLIC_URL=https://patchforge.example.com` in `.env` and recreate the API
2. set the same value in **Settings → General → Public base URL** so generated commands follow
3. re-issue enrolment commands with the new URL

Hosts must trust the certificate: `install.sh` installs `ca-certificates`, but an internal CA
must be trusted on each managed host before enrolment over TLS.

---

## Native install

Useful for a lab or when you want to edit code in place. One host runs everything.

```bash
apt-get update && apt-get install -y python3 python3-venv python3-pip
git clone https://github.com/<you>/patchforge.git /opt/patchforge && cd /opt/patchforge

python3 -m venv server/.venv
server/.venv/bin/pip install -r server/requirements.txt

# generate the dev secret once; it is gitignored
openssl rand -hex 48 > server/.dev-secret
chmod 600 server/.dev-secret

bash scripts/restart.sh            # import check, then start under systemd-run
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8099/api/v1/healthz
```

Notes for this shape:

- `scripts/restart.sh` runs under `systemd-run --user`, so the API survives logout. A plain
  `nohup … &` dies with the session and looks like a crash an hour later.
- SQLite is the default (`server/pf.db`). Fine for a lab; Postgres for anything shared.
- The operator scripts (`selftest.py`, `reissue-token.py`, `setup-cache-repo.py`,
  `rollback-selftest.py`) run **on this host**, never on a managed host.

---

## Post-install checklist

- [ ] bootstrap password changed, `.env` mode `0600`
- [ ] `PF_PUBLIC_URL` and Settings → General → Public base URL agree
- [ ] TLS in front, or the network path documented as internal-only
- [ ] first backup taken and a restore rehearsed — see [maintenance.md](maintenance.md)
- [ ] agent version on each host recorded (`grep AGENT_VERSION /usr/local/lib/patchforge/agent.py`)
- [ ] a schedule created **inside your uptime window** (schedules use the server's local time;
      a 02:00 cron on a host that powers off at 01:00 will never fire)
- [ ] two-person rule enabled on production groups only

## Removing

```bash
docker compose down           # keeps volumes: data survives
docker compose down -v        # deletes the database, the repository cache and GPG keys
```

`down -v` is irreversible and destroys the audit trail. Export what you need first.

## Installing the tooling from GitHub

The repository can serve both the host tooling and the agent, so no file has to be copied
between machines. Raw URLs are unauthenticated, so the repository must be **public** for this
to work.

Host tooling (cutover + verification):

    curl -fsSL https://raw.githubusercontent.com/ajorho/patchforge/main/scripts/rollout-host.sh \
      | sudo PF_PUBLIC_URL=https://patchforge.your-domain PF_TOOLS_BASE=https://raw.githubusercontent.com/ajorho/patchforge/main/scripts bash

Agent (replacing or first install, same one-liner the server hosts):

    curl -fsSL https://raw.githubusercontent.com/ajorho/patchforge/main/deploy/install.sh \
      | sudo PF_SERVER=https://patchforge.your-domain PF_TOKEN=the-token-from-the-console \
             PF_AGENT_BASE=https://raw.githubusercontent.com/ajorho/patchforge/main/agent bash

`rollout-host` records `PF_PUBLIC_URL` and `PF_TOOLS_BASE` into `/etc/patchforge/tools.env`,
so every later `sudo point-host-at-repo` / `sudo check-host-repo` needs no environment at all.

Precedence for the agent download: `PF_AGENT_URL` (full URL) → `PF_AGENT_BASE` (directory) →
`<PF_SERVER>/agent`. The server path stays the default because it works with no internet.
