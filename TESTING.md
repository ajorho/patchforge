# Testing PatchForge

Four tiers, cheapest first. Each tier answers a different question — do not skip to
tier 3 and then wonder whether tier 1 was broken.

| Tier | Question it answers | Time | Needs |
|---|---|---|---|
| 0 | Is the product logic and UX sane? | 2 min | A browser |
| 1 | Does the API actually boot and behave? | 15 min | python3 (no Docker, no DB) |
| 2 | Does the real deployment work? | 20 min | Docker + Compose |
| 3 | Does the *differentiator* work — patching with no internet? | 1–2 h | A test VM + GPG key |

Everything below assumes the code is at `/opt/hermes/workspace/patchforge` (it is, on patchforge.example.com).

---

## Tier 0 — the console (2 minutes, zero install)

The file `ui/index.html` runs standalone with demo data. If you have it locally, open
it in a browser; in Hermes it renders in the preview pane.

What to click and what each click proves:

1. **Overview** — KPIs, compliance gauge, repository strip, most-widespread updates.
   *Proves:* the information an operator needs is on one screen, and every number is
   traceable to hosts/packages/jobs.
2. **Hosts → "Needs updates"** — filter narrows the table. *Proves:* inventory filtering
   is server-side by design, not client-side over a full dump.
3. **Hosts → "Plan patch"** — jumps to the queue with a dry-run message. *Proves:*
   nothing is applied before approval.
4. **Patches → click the `ct-nextcloud01` row** — the plan opens: 6 packages, from→to
   versions, one **blocked** entry with `not_in_snapshot`. *Proves the core safety
   property:* a version that is not in the pinned snapshot is refused, not substituted.
5. **Patches → "Approve & schedule" on `ct-nextcloud01`** — red refusal: *two-person
   rule*. **Then approve `ph-rocky01`** — accepted. *Proves:* the gate is contextual,
   not a blanket block, and it is enforced on the server side (the UI just renders the
   refusal).
6. **Repositories → "Host bootstrap" on a repo** — shows the exact `sources.list` /
   `.repo` / `apk` fragment that repoints a host at the mirror. *Proves:* the mirror is
   consumable by a real host with no agent-side magic.
7. **Repositories → "Sync now"** — the snapshot bar grows, previous snapshot stays live.
   *Proves:* atomic publish semantics.
8. **Audit trail → "Verify hash chain"** — chain valid, head hash shown. *Proves:* the
   evidence model an auditor will ask for.

This tier validates design and interaction, **not** the Python code. It uses demo data.

---

## Tier 1 — API in dev mode (no Docker, no Postgres)

On patchforge.example.com (or any box with python3 ≥ 3.10):

```bash
cd /opt/hermes/workspace/patchforge/server
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt

export PF_ENV=dev
export PF_DATABASE_URL="sqlite:///./pf.db"
export PF_SECRET_KEY="$(openssl rand -hex 48)"
export PF_BOOTSTRAP_ADMIN="admin@patchforge.lab"
export PF_BOOTSTRAP_PASSWORD="ChangeMe-2026"
export PF_REPO_ROOT="/opt/hermes/workspace/patchforge/data/repo"

uvicorn app.main:app --host 0.0.0.0 --port 8099
```

Expected output: `Uvicorn running on http://0.0.0.0:8099`, then a log line
`bootstrap admin created: admin@patchforge.lab — change this password`.
Open `http://192.168.1.20:8099/` → the console; `http://192.168.1.20:8099/api-docs` → Swagger.

In a **second** shell, run the smoke test — it drives the whole control plane and
prints PASS/FAIL per check:

```bash
cd /opt/hermes/workspace/patchforge
./scripts/smoke-test.sh http://127.0.0.1:8099
```

Expected (9 checks):

```
  PASS GET /api/v1/healthz → 200
  PASS login → 200 (token 214 chars)
  PASS group created (is_production=true)
  PASS host created + enrollment token issued
  PASS agent enrolled, per-host API key issued
  PASS enrollment token replay rejected (401)
  PASS report ingested (3 packages)
  PASS inventory shows 2 pending update(s)
  PASS job <uuid> created with 2 package(s) in the plan
  PASS self-approval on a production group refused (403)
  PASS second user created with role=approver
  PASS approval by a second person accepted
  PASS hash chain verified (N entries)
 13 passed, 0 failed
```

Unit tests (planner, snapshot pinning, two-person rule, version ordering):

```bash
cd /opt/hermes/workspace/patchforge/server && pytest
```

Reset between runs: `rm -f pf.db`.

---

## Tier 2 — the real deployment (Docker)

```bash
cd /opt/hermes/workspace/patchforge
cp .env.example .env
```

Edit `.env` — set **four** values, leave the rest:

```
POSTGRES_PASSWORD=<openssl rand -hex 24>
PF_SECRET_KEY=<openssl rand -hex 48>
PF_BOOTSTRAP_ADMIN=admin@patchforge.lab
PF_BOOTSTRAP_PASSWORD=ChangeMe-2026
PF_PUBLIC_URL=http://192.168.1.20
PF_HTTP_PORT=8080
```

```bash
docker compose up -d --build
docker compose ps          # api + edge + database should be "running"/"healthy"
docker compose logs -f api # wait for the bootstrap admin line, then Ctrl-C
```

Then the same smoke test, against the edge:

```bash
PF_ADMIN_EMAIL=admin@patchforge.lab PF_ADMIN_PASSWORD=ChangeMe-2026 \
  ./scripts/smoke-test.sh http://127.0.0.1:8080
```

What "passing" looks like: identical PASS list, plus
`curl -sI http://127.0.0.1:8080/repo/` returns **403/404** (not a directory listing) —
`autoindex off` and read-only GETs are working.

---

## Tier 3 — the differentiator: patch a host that has no internet

This is the test that matters. A host must update **only** from PatchForge.

### 3.1 Import the Ubuntu archive key (once, on the server)

```bash
docker compose exec api bash -lc '
  mkdir -p /run/secrets/gnupg && chmod 700 /run/secrets/gnupg
  gpg --homedir /run/secrets/gnupg --keyserver hkps://keyserver.ubuntu.com \
      --recv-keys 871920D1991BC93C'
```

### 3.2 Create a small mirror — `main`/`amd64`/`noble-security` only

Keep it to a few GB for a first run. Use the API (Swagger at `/api-docs` is the
easiest surface: **POST /api/v1/repositories → Try it out**):

```json
{
  "name": "Ubuntu 24.04 security",
  "ecosystem": "deb",
  "upstream_url": "http://security.ubuntu.com/ubuntu",
  "dist": "noble-security",
  "components": "main",
  "archs": "amd64",
  "gpg_key_fingerprint": "871920D1991BC93C",
  "publish_slug": "ubuntu-noble-security",
  "mode": "mirror"
}
```

Then `POST /api/v1/repositories/{id}/sync`, and watch progress:

```bash
curl -s -H "Authorization: Bearer $TOKEN" \
  http://127.0.0.1:8080/api/v1/repositories/{id}/runs | head -c 1200
```

Success = `"state":"succeeded"`, `"stage":"published"`, a `snapshot_id`, and a manifest
hash. Failure is contained: the run is marked `failed`, the previous `current` symlink
is untouched, and the log names the exact stage.

### 3.3 Verify integrity, then point a test VM at it

```bash
curl -sX POST -H "Authorization: Bearer $TOKEN" \
  http://127.0.0.1:8080/api/v1/snapshots/{snapshot_id}/verify
# → {"ok":true,"index_files":N,"packages_checked":500,...}

curl -s -H "Authorization: Bearer $TOKEN" \
  http://127.0.0.1:8080/api/v1/repositories/{id}/bootstrap
# → the exact sources.list fragment
```

On the **test VM** (a throwaway Ubuntu 24.04 — not a production host):

```bash
curl -fsSL http://192.168.1.20:8080/repo/ubuntu-noble-security/keys/patchforge.asc \
  | gpg --dearmor -o /etc/apt/keyrings/patchforge.gpg   # once the key is published
echo 'deb [signed-by=/etc/apt/keyrings/patchforge.gpg] http://192.168.1.20:8080/repo/ubuntu-noble-security noble-security main' \
  > /etc/apt/sources.list.d/patchforge.list
mv /etc/apt/sources.list /etc/apt/sources.list.disabled     # cut the internet path
apt-get update && apt-get -s upgrade | head -20             # must resolve from the mirror
```

**Pass criteria:** `apt-get update` succeeds with no upstream access, and
`apt-get -s upgrade` lists packages whose origin is your mirror. That is the Phase 2
exit criterion from the roadmap.

### 3.4 Full loop — enrolled host, approved job, rollback

1. `POST /api/v1/hosts` → copy the `install_command` → run it as root on the VM.
2. Wait one report interval (or run `sudo PF_SERVER=… patchforge-agent report`).
3. `POST /api/v1/policies` (group = the VM's group, `security_only: true`), then
   `POST /api/v1/patch-runs`.
4. Approve as a **second** user (the smoke test shows how to create one).
5. The agent picks the job up within `PF_POLL` (60 s), applies it, streams the result.
   `GET /api/v1/jobs/{id}` → `state: succeeded`, exit code 0, log attached.
6. `POST /api/v1/jobs/{id}/rollback` → a new job pinned to the **previous snapshot**,
   pending approval. Approve and let it run; the package returns to the old version
   with its own audit trail.

### 3.5 The negative test (do this — it is the point)

Craft a plan manually with a version that is **not** in the snapshot (e.g. edit a job's
plan through the admin API, or stop the mirror mid-sync and plan against the next one).
Expected: the job's `blocked` list carries `not_in_snapshot`, the approval endpoint
returns **409 snapshot drift**, and nothing executes. If you ever see a package install
that is not in the snapshot manifest, that is a P1 bug — tell me immediately.

---

## Troubleshooting — the failures I expect first

| Symptom | Cause | Fix |
|---|---|---|
| `ImportError: email-validator is not installed` | dependency not in the venv | `pip install -r requirements.txt` again |
| `RuntimeError: PF_SECRET_KEY must be set` | `PF_ENV` not `dev` and no key | set `PF_ENV=dev` or export `PF_SECRET_KEY` |
| `401 invalid credentials` in the smoke test | bootstrap email/password differ from what you exported | the env vars are read **at startup** — restart uvicorn after changing them |
| `503`/connection refused on :8080 | edge up before api | `docker compose logs api`; edge retries, wait 20 s |
| `unknown limit_req_zone "agents"` | nginx started before the zone directive was in place | `docker compose restart edge` (the zone is defined at the top of `edge.conf`) |
| sync fails `required tool not installed: aptly` | running the API outside the container | tier 3 requires the Docker image, not the venv |
| sync fails at `verify-key` | archive key not in the container keyring | repeat 3.1 |
| `apt-get update` fails `NO_PUBKEY` on the VM | internal signing key not yet published | import `/repo/<slug>/keys/patchforge.asc` first |
| job created with empty plan | host reported no `available_version` (no update offered *from the mirror*) | confirm the host's sources point at PatchForge, then re-report |
| `409 snapshot drift` on approve | the plan references a version the snapshot does not serve | re-run the policy — this is the guard working, not a bug |

## What I can and cannot verify from here

My terminal is a sandbox container with no python, docker, curl or browser, so I cannot
boot this for you. `scripts/smoke-test.sh` passed `bash -n` (syntax) and every Python
module passed a syntax check, but **nothing has executed**. If a step fails, paste the
FAIL line plus the JSON body and I will fix the code — that loop is fast because the
smoke test names the exact endpoint that broke.
