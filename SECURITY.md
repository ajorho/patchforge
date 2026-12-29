# Security policy

## Reporting a vulnerability

Do not open a public issue for a security problem. Report it privately via GitHub's
*Security → Report a vulnerability* on this repository, and include:

- affected component and version (`/api/v1/healthz` output, agent `--version`)
- a minimal reproduction, or a clear description of the conditions
- impact: what an attacker gains, and from what position (network, agent host, console user)

Expect an acknowledgement within a few days. This is a single-maintainer project; there is no
bug bounty and no formal SLA.

## Supported versions

Only the latest released line receives fixes. The API and agent are versioned separately — see
[versioning.md](docs/versioning.md) for the compatibility matrix.

## Design notes

| Control | Implementation |
|---|---|
| Agent authentication | per-host API key, `pfa_<host-id>_<secret>`, stored SHA-256 hashed at rest; sent as a bearer header |
| Console authentication | JWT (HS256) signed with `PF_SECRET_KEY`; 15-minute lifetime; no refresh token |
| Password storage | argon2id hashes, with a policy: 12+ characters, mixed case, one digit |
| Authorisation | role → permission catalogue, enforced per route; the console disables what the API would refuse |
| Least privilege on hosts | the agent holds no credentials for other hosts and accepts no inbound connections |
| Command execution | package names are validated against a strict pattern and passed as argv, never through a shell |
| Audit integrity | append-only hash chain; every mutation records actor, path, IP and a before/after diff |
| Secrets | `.env` and the agent key file are `0600`; nothing secret is committed |

## Hardening checklist

- [ ] `PF_SECRET_KEY` set to `openssl rand -hex 48`; never the generated per-process default
- [ ] bootstrap admin password changed immediately after first sign-in
- [ ] TLS in front of the edge; hosts trust the issuing CA
- [ ] `.env` and any `.dev-secret` mode `0600`, owned by the service account
- [ ] two-person rule enabled on production groups
- [ ] API not reachable from untrusted networks without a reverse proxy or firewall rule
- [ ] database port not published (Compose keeps it on the internal network only)
- [ ] regular, rehearsed backups — see [maintenance.md](docs/maintenance.md)

## Known limitations

These are deliberate, documented gaps rather than oversights:

- **No refresh token** — a session dies after `PF_ACCESS_TTL` seconds. A password reset does
  **not** revoke sessions already issued; deactivate the account if compromise is suspected.
- **No token revocation list** — JWTs are stateless, so there is nothing server-side to revoke.
- **Role bindings are global** — permissions apply per role across the instance; per-group role
  scoping is future work.
- **Single node** — the API assumes one writer. Multiple replicas against one database are
  untested.
- **Agent auto-update is pull-based** — an agent below the supported line keeps working via a
  compatibility shim, but it does not upgrade itself.
