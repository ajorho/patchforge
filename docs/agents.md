# Agent management

The agent is a single Python file using only the standard library (`python3.8+`). It dials
**out** to the API, so managed hosts need no inbound port, no stored credentials for anything
else, and no special network position.

```
/usr/local/lib/patchforge/agent.py     the agent itself (downloaded from the server)
/var/lib/patchforge/agent.json         host id + API key, mode 0600
/etc/systemd/system/patchforge-agent.service
```

---

## Install

### From the console (recommended)

**Hosts → Add host** → pick a group → copy the command:

```bash
curl -fsSL https://patchforge.example.com/install.sh | \
  PF_SERVER=https://patchforge.example.com PF_TOKEN=<single-use-token> bash
```

The token is single use and expires in 15 minutes. The installer:

1. detects the package family (deb/rpm/apk) and ensures `python3` ≥ 3.8, installing it if needed
2. ensures `ca-certificates` when `PF_SERVER` is HTTPS
3. fetches the agent with `curl`, falling back to `wget`, and refuses an empty download
4. writes the systemd unit and starts it — or, on a host without systemd, falls back to
   `@reboot` cron plus a background start, with a warning
5. enrols first and only then claims success: a host that cannot run the agent never looks
   enrolled

### Manual

```bash
install -d -m 0755 /usr/local/lib/patchforge /var/lib/patchforge
curl -fsS https://patchforge.example.com/agent/patchforge-agent.py \
  -o /usr/local/lib/patchforge/agent.py
chmod 0755 /usr/local/lib/patchforge/agent.py

PF_SERVER=https://patchforge.example.com \
  python3 /usr/local/lib/patchforge/agent.py enroll --token <token>
```

Then create the unit yourself (copy the one `install.sh` writes) or run it under your own
supervisor.

---

## Access model

Managed hosts are reached as a **normal user with sudo**, not as root. Nothing in the
product or these scripts needs root SSH: the installer is run with `sudo bash`, the agent
runs as a systemd service, and the operator scripts are invoked as
`sudo /usr/local/sbin/<script>`.

## Everyday commands

Run these **on the managed host**.

```bash
# version
python3 /usr/local/lib/patchforge/agent.py --version

# service state
systemctl status patchforge-agent --no-pager
systemctl start   patchforge-agent
systemctl stop    patchforge-agent
systemctl restart patchforge-agent
systemctl enable  patchforge-agent          # survive reboot
systemctl disable patchforge-agent

# follow the log live
journalctl -u patchforge-agent -f
journalctl -u patchforge-agent -n 200 --no-pager

# one-off inventory report (does not touch the service; proves auth + connectivity)
python3 /usr/local/lib/patchforge/agent.py report

# run in the foreground with a fast poll, for debugging
systemctl stop patchforge-agent
timeout 60 python3 -u /usr/local/lib/patchforge/agent.py run --poll 5 --interval 3600
```

The agent's stdout is captured by journald, so `journalctl` is the log — there is no separate
agent log file unless you installed without systemd (then `/var/log/patchforge-agent.log`).

---

## Verify connectivity

From the host, in increasing order of specificity:

```bash
# 1. is the API reachable and healthy?
curl -fsS https://patchforge.example.com/api/v1/healthz

# 2. is this host enrolled, and is the key file intact?
ls -l /var/lib/patchforge/agent.json          # expect -rw------- root root
python3 -c "import json;d=json.load(open('/var/lib/patchforge/agent.json'));print(d['host_id'])"

# 3. does the server accept the key? (this posts a full inventory)
python3 /usr/local/lib/patchforge/agent.py report

# 4. is the unit actually polling?
journalctl -u patchforge-agent -n 20 --no-pager
```

In the console the host shows **last report** and **agent version**. `awaiting report` means
the agent has never successfully checked in.

If `report` returns `401`/`403`, the key is stale — re-enrol from the drawer (**Re-enrol
agent**) or with the operator script on the server:

```bash
python3 scripts/reissue-token.py <hostname> --public https://patchforge.example.com
```

---

## Upgrade the agent

```bash
# on the host — reuses the existing API key, no re-enrolment needed
curl -fsS https://patchforge.example.com/update-agent.sh | \
  PF_SERVER=https://patchforge.example.com bash
grep AGENT_VERSION /usr/local/lib/patchforge/agent.py
```

The updater refuses to run on an unenrolled machine (exit 2) — which is what happens if you
paste it on the PatchForge server, where no agent exists. It validates the download, installs
over the old file, restarts the unit and verifies the unit is `active` afterwards.

Fleet-wide:

```bash
for h in host1 host2 host3; do
  ssh "$h" 'curl -fsS https://patchforge.example.com/update-agent.sh | PF_SERVER=https://patchforge.example.com bash'
done
```

Keep agent and API in step: a 0.2.x agent with a 0.1.x API still works, but the reverse can put
a job in `approved` forever. See [versioning.md](versioning.md).

---

## Behaviour worth knowing

| Timer | Default | What happens |
|---|---|---|
| `PF_POLL` | 60 s | poll for jobs and for an operator's refresh request |
| `PF_INTERVAL` | 3600 s | full inventory report |
| `PF_METADATA_INTERVAL` | 21600 s | `apt-get update` / `dnf -q makecache` / `apk update`, then report |

- A job runs in a **worker thread**, so polling continues while apt works — an operator's
  "Refresh inventory" is received mid-run and deferred rather than lost.
- The metadata pass is skipped while a transaction holds the package lock, which is why the
  agent never deadlocks against itself.
- Inventory includes a package-health line (`dpkg --audit` / `dnf check`), surfaced in the
  console as **needs repair** — a dirty package database refuses every later run.

### Exit codes from a run (visible in the job details)

| Code | Meaning |
|---|---|
| 0 | success |
| 2 | refused a suspicious package name |
| 3 | a planned package is no longer installed on the host |
| 4 | version mismatch against configured repositories, or a rollback target no longer offered |
| 5 | unsupported package manager |
| 6 | the host's package database is dirty and could not be repaired automatically |
| 100+ | the underlying package manager's own failure (see the log) |

---

## Uninstall

```bash
systemctl disable --now patchforge-agent
rm -f /etc/systemd/system/patchforge-agent.service
systemctl daemon-reload
rm -rf /usr/local/lib/patchforge /var/lib/patchforge
```

Then delete the host in the console so its stale record and history do not linger.

## Updating the agent from GitHub

    sudo curl -fsSL https://raw.githubusercontent.com/ajorho/patchforge/main/deploy/update-agent.sh \
      | PF_SERVER=https://patchforge.your-domain \
        PF_AGENT_BASE=https://raw.githubusercontent.com/ajorho/patchforge/main/agent bash

`PF_AGENT_BASE` is only the source of the file; the agent still talks to `PF_SERVER` and keeps
its existing API key, so `agent_version` changes on the next check-in and nothing else does.
