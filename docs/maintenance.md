# Maintenance

---

## Backup

Everything that is not reproducible lives in two places plus your `.env`:

| Item | Compose | Native |
|---|---|---|
| Database (jobs, hosts, audit trail) | volume `pgdata` | `server/pf.db` (+ `-wal`, `-shm`) |
| Repository cache / snapshots | volume `repo` | `data/repo/` |
| Signing keys (mirror mode only) | volume `gpg` | `PF_GPG_HOME` |
| Secrets | `.env` | `.env`, `server/.dev-secret` |

The repository cache is **not** worth backing up: every byte is re-fetchable from upstream. The
database is the irreplaceable part — it *is* the audit trail.

### Compose

```bash
mkdir -p /var/backups/patchforge
STAMP=$(date +%F)

docker compose exec -T database pg_dump -U patchforge -Fc patchforge \
  > /var/backups/patchforge/patchforge-$STAMP.dump

cp -a .env /var/backups/patchforge/env-$STAMP        # 0600
chmod 600 /var/backups/patchforge/*
```

### Native (SQLite)

`sqlite3`'s `.backup` is safe while the API is running; copying the file mid-write is not.

```bash
sqlite3 server/pf.db ".backup '/var/backups/patchforge/pf-$STAMP.db'"
```

If `sqlite3` is not installed, stop the API, copy `pf.db` plus `-wal`/`-shm`, and start it again.

### What a good backup looks like

- taken on a schedule that matches your tolerance for losing audit entries (daily is typical)
- stored off the PatchForge host
- **rehearsed**: a backup nobody has restored is a hope, not a backup

---

## Restore

```bash
# Compose
docker compose stop api
docker compose exec -T database pg_restore -U patchforge -d patchforge --clean --if-exists \
  < /var/backups/patchforge/patchforge-2026-01-15.dump
docker compose start api
curl -fsS http://127.0.0.1:8080/api/v1/healthz
```

```bash
# Native
systemctl stop patchforge-api        # or: pkill -f "uvicorn app.main"
cp /var/backups/patchforge/pf-2026-01-15.db server/pf.db
rm -f server/pf.db-wal server/pf.db-shm
bash scripts/restart.sh
```

Verify after any restore:

```bash
curl -fsS -H "Authorization: Bearer $TOKEN" http://127.0.0.1:8080/api/v1/audit/verify
#   {"ok": true, "checked": N, "head": "…"}      ← the chain must still verify
```

The chain verifying after a restore is the proof that the restored trail is the real one.

---

## Monitoring

### Liveness and identity

```bash
curl -fsS http://127.0.0.1:8080/api/v1/healthz      # {"status":"ok","env":"production","version":"0.1.0"}
```

Point any monitor at it. A 200 means the API is up; the `version` field answers "what is
running?" without inspecting images.

### Fleet state

```bash
TOKEN=$(curl -fsS -X POST http://127.0.0.1:8080/api/v1/auth/login \
  -H 'content-type: application/json' \
  -d '{"email":"admin@patchforge.example.com","password":"…"}' | jq -r .access_token)

curl -fsS -H "Authorization: Bearer $TOKEN" http://127.0.0.1:8080/api/v1/dashboard/summary | jq
```

Numbers worth alerting on:

| Signal | Why it matters |
|---|---|
| `fleet.stale` / hosts whose `last_seen_at` is older than 2 h | agent down or network broken |
| `patching.pending_approval` growing | nobody is approving; patching has quietly stopped |
| hosts with `labels.pkg_health` set | a dirty package database refuses every run |
| `repo cache %` approaching the ceiling | eviction starts; expect refetches |
| disk free on the repo volume | a full disk fails writes and syncs |

### Audit chain

Run `GET /api/v1/audit/verify` (or the console button) on a schedule, weekly is enough. `ok:
false` names the first entry whose hash no longer matches — that is the moment to pull backups
and find out who touched the database.

### Disk

```bash
docker system df
du -sh /srv/repo/_cache/*           # inside the api container
du -sh /var/lib/postgresql/data     # inside the database container
```

---

## Retention

| Data | Policy | Where to change it |
|---|---|---|
| Package cache | LRU eviction at `PF_CACHE_MAX_BYTES`, plus entries unused for `PF_CACHE_INACTIVE_DAYS` | environment |
| Snapshots | keep `PF_KEEP_LAST_N` (8) and `PF_KEEP_DAYS` (60) | environment; per-repository retention buttons in the console |
| Jobs | kept — they are the evidence | prune manually only if you accept the audit loss |
| Audit entries | append-only, never pruned by the app | archive the table if it grows past your comfort |
| Agent logs | journald's own rotation | `journalctl --vacuum-time=30d` |
| Container logs | Docker's json-file driver, unbounded by default | add `logging: {driver: json-file, options: {max-size: 10m, max-file: 3}}` |

The cache shrinking is normal: eviction is the feature that keeps a 30 GiB ceiling honest.

---

## Routine schedule

| Cadence | Task |
|---|---|
| daily | check for `failed` runs and stale hosts; confirm the backup job ran |
| weekly | verify the audit chain; read `scripts/selftest.py` output; glance at cache % and disk |
| monthly | `docker compose build --pull` (or `pip install -U -r`) and upgrade one host first; test a rollback on a lab host; rehearse a restore |
| per release | follow the checklist in [versioning.md](versioning.md) |
| after any incident | rollback the run, **put the host on hold**, then investigate |

---

## Incident playbook: a patch broke something

1. **Hold the host** (Hosts → drawer → *Put on hold*) so no schedule re-applies the change.
2. **Rollback** the run (Patches → the run → *Rollback*), approve it, watch the live log.
3. If rollback says `no longer offered`, the older build is gone: restore the package from your
   own snapshot or backup, or rebuild the host from the image it was built from.
4. Record what happened in the turn's audit trail; both actions are already audited with your
   account attached.
5. Release the hold only after the host is verified healthy.

---

## Capacity notes

- Cache: a 20-host Ubuntu fleet typically needs 2–20 GB; a full mirror of one suite per
  architecture is 60–80 GB and should not share a volume with anything else.
- Database: ~100 bytes per audit entry plus JSON payloads; 100k entries is tens of MB.
- CPU: sync and cache work is I/O bound. One vCPU is enough for a small fleet; the `.deb`
  serving path is `sendfile`-backed by the edge.
